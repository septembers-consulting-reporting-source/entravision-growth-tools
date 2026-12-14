"""Auto category match checks. Run: python3 tests/check_match.py
Scores a synthetic library (the exporter's format, built from the Ford
fixture's own category) against sample pages, and checks every fetch safety
rule with a fake resolver and a fake connection. No network."""
import io, json, os, sys, tempfile

# Round 622: every temporary folder this file makes lives under one folder of
# its own, removed when the file exits, so a run leaves nothing behind.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import library  # noqa: E402
import match  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

with open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8") as fh:
    FORD = json.load(fh)["category"]

def cat(cid, name, path, pos, selectable=True):
    return {"id": cid, "xref": str(cid), "name": name, "path": path + [name], "selectable": selectable,
            "pos": pos, "neg": [0], "rsa": []}

AUTO = ["Automotive", "Car Dealers"]
doc = {"root": "Automotive", "negativeDictionary": ["free"], "categories": [
    {"id": 1, "name": "Automotive", "path": ["Automotive"], "selectable": False},
    cat(FORD["id"], FORD["name"], AUTO + ["Ford Dealers"], FORD["positives"]),
    cat(11, "Ford Truck Dealers", AUTO + ["Ford Dealers"], ['"ford truck"', '"ford truck dealer"', '"f150 dealer"']),
    cat(12, "Ford Mustang", AUTO + ["Ford Dealers"], ['"ford mustang"', '"mustang gt"', '"new mustang"']),
    cat(13, "Chevrolet Dealers - General", AUTO + ["Chevrolet Dealers"], ['"chevy dealer"', '"chevrolet dealer"', '[chevy]']),
    cat(14, "Toyota Dealers - General", AUTO + ["Toyota Dealers"], ['"toyota dealer"', '"toyota camry"', '[toyota]']),
    cat(15, "Used Ford", AUTO + ["Used Car Dealers"], ['"used ford"', '"pre owned ford"'], selectable=False),
    cat(20, "Plumbers", ["Home Services"], ['"plumber"', '"emergency plumber"', '"drain cleaning"']),
    cat(21, "Empty Leaf", ["Home Services"], []),
]}
tmp = tempfile.mkdtemp()
path = os.path.join(tmp, "lms_automotive_library_2026-10-13.json")
with open(path, "w") as fh:
    json.dump(doc, fh)
lib = library.load(path)

FORD_PAGE = """<!doctype html><html><head><title>Sunset Ford | New Ford Dealer in Los Angeles</title>
<meta name="description" content="Shop new Ford cars, SUVs and hybrids at our Ford dealership. Buy new Ford models.">
<script>var chevy = "toyota toyota toyota dealer";</script><style>.plumber{}</style></head>
<body><h1>Your Ford dealer</h1><h2>New Ford SUV, sedan, coupe and crossover models</h2>
<p>Visit our Ford showroom to purchase a new Ford car, a Ford hybrid, a Ford sports car or a Ford crossover.
Purchase Ford with financing. The new Ford sedan and new Ford hybrid cars are in stock.</p></body></html>"""

# ---- extract
page = match.extract(FORD_PAGE)
check("extract reads the title", page["title"].startswith("Sunset Ford"), page["title"])
check("extract reads the meta description", "Ford dealership" in page["description"], page["description"])
check("extract reads headings", "Your Ford dealer" in page["headings"], page["headings"])
check("extract skips scripts and styles", "toyota" not in json.dumps(page).lower() and "plumber" not in json.dumps(page).lower())
check("extract survives broken markup", isinstance(match.extract("<p>ford <b>dealer<"), dict))
check("extract caps the text it keeps", len(match.extract("<p>" + "ford " * 100000 + "</p>")["text"]) <= match.MAX_TEXT)

# ---- words
check("plural s is dropped", match.words("Dealers SUVs glass") == ["dealer", "suv", "glass"], match.words("Dealers SUVs glass"))
check("stop words and punctuation out", match.words("The Ford-Dealer, of LA!") == ["ford", "dealer", "la"])

# ---- suggest
res = match.suggest(lib, page, url="https://www.sunsetford.com/")
ids = [r["id"] for r in res]
check("the Ford fixture category is the top suggestion", ids[:1] == [FORD["id"]], res[:3])
check("its similarity is at least the cutoff", res and res[0]["sim"] >= match.MIN_SIMILARITY, res[:1])
check("Chevrolet, Toyota and Plumbers are not suggested", not {13, 14, 20} & set(ids), ids)
check("a category without keywords is never suggested", 21 not in ids and 1 not in ids)
check("ranks are 1, 2, 3 in order", [r["rank"] for r in res] == list(range(1, len(res) + 1)))
check("each suggestion carries its path and readiness",
      all(isinstance(r["path"], list) and r["path"][-1] == r["name"] and isinstance(r["ready"], bool) for r in res))
check("similarity is between 0 and 1", all(0 <= r["sim"] <= 1 for r in res))
check("sorted by similarity", [r["sim"] for r in res] == sorted((r["sim"] for r in res), reverse=True))
check("limit is kept", len(match.suggest(lib, page, limit=1)) <= 1)
check("limit 0 gives nothing", match.suggest(lib, page, limit=0) == [])
check("threshold 1.01 gives nothing", match.suggest(lib, page, threshold=1.01) == [])
check("an empty page gives nothing", match.suggest(lib, {"title": "", "text": ""}) == [])
plumb = match.suggest(lib, "<h1>Emergency plumber</h1><p>Drain cleaning and plumbers near you</p>")
check("plain text works and a plumbing site gets Plumbers", [r["id"] for r in plumb][:1] == [20], plumb)
toy = match.suggest(lib, match.extract("<title>Toyota dealer</title><p>New Toyota Camry at your Toyota dealer</p>"))
check("a Toyota site gets Toyota and not Ford", [r["id"] for r in toy][:1] == [14] and FORD["id"] not in [r["id"] for r in toy], toy)
check("the url's name adds words", "sunsetford" in match._url_words("https://www.sunsetford.com/new") and
      "new" not in match._url_words("https://www.sunsetford.com/new"))
same = match.suggest(lib, page) == match.suggest(lib, page)
check("the same page gives the same answer", same)
# a non selectable category is still suggested, flagged not ready (LMS shows them too)
used = match.suggest(lib, "<p>Used Ford and pre owned Ford cars</p>")
u = [r for r in used if r["id"] == 15]
tdoc = {"negativeDictionary": ["free"], "categories": [cat(31, "Boat Dealers", ["Marine", "Sales", "Local"], ['"boat dealer"'], selectable=False),
                                                cat(32, "Boat Dealers", ["Marine"], ['"boat dealer"'])]}
tpath = os.path.join(tmp, "lms_marine_library_2026-10-13.json")
with open(tpath, "w") as fh:
    json.dump(tdoc, fh)
tie = match.suggest(library.load(tpath), "<p>Boat dealer</p>")
check("at equal similarity a ready category ranks above a not selectable one",
      [r["id"] for r in tie] == [32, 31] and tie[0]["sim"] == tie[1]["sim"], tie)
check("a non selectable category is flagged not ready", u and u[0]["ready"] is False, used)

# ---- fetch safety (fake resolver, fake connection; no network)
def resolver_for(*ips):
    def r(host, port, *_a):
        return [(2, 1, 6, "", (ip, port)) for ip in ips]
    return r

class Resp:
    def __init__(self, status=200, body=b"<title>Ford dealer</title>", headers=None):
        self.status, self._body = status, io.BytesIO(body)
        self._h = {"Content-Type": "text/html; charset=utf-8"} if headers is None else headers
    def getheader(self, k, d=None):
        return self._h.get(k, d)
    def read(self, n):
        return self._body.read(n)

class Conn:
    log = []
    def __init__(self, responses):
        self.responses = responses
    def __call__(self, scheme, host, ip, port, timeout):
        Conn.log.append((scheme, host, ip, port))
        outer = self
        class C:
            def request(self, *a, **k):
                self.req = (a, k)
            def getresponse(self):
                return outer.responses.pop(0)
            def close(self):
                pass
        return C()

def fetch_err(url, *ips, responses=None, **kw):
    try:
        match.fetch(url, resolver=resolver_for(*(ips or ("93.184.216.34",))),
                    connect=Conn(responses if responses is not None else [Resp()]), **kw)
        return None
    except match.FetchError as exc:
        return str(exc)

check("a public site is read", match.fetch("https://dealer.example/", resolver=resolver_for("93.184.216.34"),
                                         connect=Conn([Resp()])) == "<title>Ford dealer</title>")
for ip in ("127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254", "100.64.0.1",
           "0.0.0.0", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "224.0.0.1",
           "2002:7f00:1::", "2001:0:4136:e378:8000:63bf:3fff:fdd2"):
    check(f"a private or special address {ip} is refused", fetch_err("https://dealer.example/", ip) is not None)
check("one private address among public ones is refused",
      fetch_err("https://dealer.example/", "93.184.216.34", "10.0.0.1") is not None)
check("the connection goes to the checked address", Conn.log and Conn.log[0][2] == "93.184.216.34", Conn.log[:1])
for bad in ("ftp://dealer.example/", "file:///etc/passwd", "javascript:alert(1)", "https://dealer.example:8080/",
            "https://user:pw@dealer.example/", "https://127.0.0.1/", "http://[::1]/", "https:///nohost", "",
            "https://dealer.example:99999/"):
    check(f"{bad or 'an empty address'} is refused", fetch_err(bad) is not None)
check("port 443 written out is fine", fetch_err("https://dealer.example:443/") is None)
def redirect_private():
    seen = []
    def r(host, port, *_a):
        seen.append(host)
        return [(2, 1, 6, "", ("127.0.0.1" if host == "internal.example" else "93.184.216.34", port))]
    try:
        match.fetch("https://dealer.example/", resolver=r,
                    connect=Conn([Resp(301, b"", {"Location": "https://internal.example/admin"}), Resp()]))
        return False
    except match.FetchError:
        return seen == ["dealer.example", "internal.example"]
check("a redirect is checked like the first address", redirect_private())
check("a redirect to ftp is refused",
      fetch_err("https://dealer.example/", responses=[Resp(302, b"", {"Location": "ftp://dealer.example/"})]) is not None)
check("a relative redirect is followed",
      fetch_err("https://dealer.example/", responses=[Resp(302, b"", {"Location": "/home"}), Resp()]) is None)
check("more than 3 redirects are refused",
      fetch_err("https://dealer.example/", responses=[Resp(302, b"", {"Location": "/a"}) for _ in range(4)] + [Resp()]) is not None)
check("a 404 is a plain message", "404" in (fetch_err("https://dealer.example/", responses=[Resp(404)]) or ""))
check("a non page (PDF) is refused",
      fetch_err("https://dealer.example/", responses=[Resp(200, b"%PDF", {"Content-Type": "application/pdf"})]) is not None)
big = match.fetch("https://dealer.example/", resolver=resolver_for("93.184.216.34"), max_bytes=1000,
                  connect=Conn([Resp(200, b"a" * 5000)]))
check("the size cap is kept", len(big) == 1000, len(big))
class Endless(Resp):
    reads = 0
    def read(self, n):
        Endless.reads += 1
        return b"a" * n
match.fetch("https://dealer.example/", resolver=resolver_for("93.184.216.34"), max_bytes=100_000, connect=Conn([Endless()]))
check("reading stops at the size cap", Endless.reads <= 2, Endless.reads)
def unresolved():
    def r(*a):
        raise OSError("no such host")
    try:
        match.fetch("https://dealer.example/", resolver=r, connect=Conn([Resp()]))
    except match.FetchError as exc:
        return "could not be found" in str(exc)
    return False
check("an unknown name says it could not be found", unresolved())
check("a deadline of zero stops before connecting", fetch_err("https://dealer.example/", deadline=0) is not None)
check("Latin 1 pages decode", match.fetch("https://dealer.example/", resolver=resolver_for("93.184.216.34"),
      connect=Conn([Resp(200, "caf\xe9".encode("latin-1"), {"Content-Type": "text/html; charset=latin-1"})])) == "caf\xe9")
check("an unknown charset falls back to utf-8", match.fetch("https://dealer.example/", resolver=resolver_for("93.184.216.34"),
      connect=Conn([Resp(200, b"ford", {"Content-Type": "text/html; charset=nonsense"})])) == "ford")

# ---- review R321 fixes
check("R321-2 NAT64 with a private IPv4 inside is refused", fetch_err("https://dealer.example/", "64:ff9b::a00:1") is not None)
check("R321-2 NAT64 with a public IPv4 inside is allowed", fetch_err("https://dealer.example/", "64:ff9b::5db8:d822") is None)
check("R321-2 the old IPv4 compatible form is refused", fetch_err("https://dealer.example/", "::7f00:1") is not None)
for cs in ("undefined", "idna"):
    check(f"R321-3 charset={cs} falls back to utf-8", match.fetch("https://dealer.example/", resolver=resolver_for("93.184.216.34"),
          connect=Conn([Resp(200, b"ford", {"Content-Type": "text/html; charset=" + cs})])) == "ford")
def idn_host():
    seen = []
    def r(host, port, *_a):
        seen.append(host)
        return [(2, 1, 6, "", ("93.184.216.34", port))]
    c = Conn([Resp()])
    match.fetch("http://b\u00fccher.example/", resolver=r, connect=c)
    return seen == ["xn--bcher-kva.example"] and Conn.log[-1][1] == "xn--bcher-kva.example"
check("R321-4 a name with accents is sent as punycode", idn_host())
check("R321-4 an invalid name is a plain message", fetch_err("http://a..b.example/") is not None)
check("R321-5 a malformed redirect is a plain message",
      fetch_err("https://dealer.example/", responses=[Resp(302, b"", {"Location": "http://[::1"})]) is not None)

import http.client, socket, threading, time
def trickle(headers_too):
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    def serve():
        c, _ = srv.accept()
        try:
            c.recv(4096)
            head = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 40\r\n\r\n"
            if headers_too:
                for b in head:
                    c.sendall(bytes([b])); time.sleep(0.2)
            else:
                c.sendall(head)
            for _ in range(40):
                c.sendall(b"a"); time.sleep(0.2)
        except OSError:
            pass
        finally:
            c.close(); srv.close()
    threading.Thread(target=serve, daemon=True).start()
    t0 = time.monotonic()
    try:
        match.fetch("http://dealer.example/", resolver=resolver_for("93.184.216.34"), timeout=1, deadline=1.5,
                    connect=lambda s, h, ip, p, t: http.client.HTTPConnection("127.0.0.1", port, timeout=t))
        msg = None
    except match.FetchError as exc:
        msg = str(exc)
    return msg, time.monotonic() - t0
for ht in (False, True):
    msg, took = trickle(ht)
    check(f"R321-1 a site trickling its {'headers' if ht else 'body'} stops at the deadline",
          msg == "The website took too long to answer." and took < 3, (msg, round(took, 2)))

src = open(os.path.join(ROOT, "match.py"), encoding="utf-8").read()
check("no em dash in match.py", "—" not in src)
check("match.py never names advertiserreports in code", "advertiserreports.com" not in src)

print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
