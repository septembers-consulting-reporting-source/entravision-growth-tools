"""Auto category match: a business website suggests library categories.

LMS does this with `getCategorySuggestions {url}`: it scores categories
against the website and keeps the best (similarity 0.7 or more, top 10).
This module is our own version of that behavior, run on our own copy of the
category library (library.py). Stdlib only.

  fetch(url)                     the page, read safely (public addresses only)
  extract(html)                  title, description, headings and body text
  suggest(lib, page, url=...)    ranked categories with a similarity 0 to 1

Similarity, and why: a category is a good match when the site uses its
words. Two parts, equal weight:
  * keyword coverage: the share of the category's positive keywords whose
    every word appears on the page (match type encoding ignored);
  * name match: the share of the category name's words found on the page,
    each word weighted by how rare it is across the library (so "ford"
    counts for more than "dealers").
Words are lowercased, cut at anything that is not a letter or digit, and a
plural "s" is dropped, so "dealers" matches "dealer". Our score is on our own
scale, not LMS's, so the cutoff is ours too (MIN_SIMILARITY, chosen on the
Ford fixture and the synthetic library in tests/check_match.py).

Never contacts advertiserreports. fetch() reads only the business website a
person typed, and only on a public address (no private, loopback, link local
or reserved address, so a typed address can never reach the host's own
network), with a size cap, a deadline and at most 3 redirects, each checked
the same way.
"""
import html.parser
import http.client
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
import urllib.parse

MIN_SIMILARITY = 0.5
TOP = 10
MAX_PAGE_BYTES = 1_000_000
MAX_TEXT = 200_000
FETCH_TIMEOUT = 8          # seconds per socket operation
FETCH_DEADLINE = 15        # seconds for the whole fetch, redirects included
MAX_REDIRECTS = 3
USER_AGENT = "Mozilla/5.0 (compatible; lms-estimate/0.3; category match)"
PORTS = {"http": 80, "https": 443}
STOP = frozenset("""a an and are as at be by for from has have in is it its of on or our the this to we
with you your general other misc more all new www com http https html""".split())
SKIP_TAGS = frozenset(("script", "style", "noscript", "svg", "template", "iframe", "object"))


class FetchError(Exception):
    """The website could not be read safely. The message is plain and shown to staff."""


# ------------------------------------------------------------------ words

def words(text):
    """Lowercase words, letters and digits only, plural s dropped, stop words out."""
    out = []
    for w in re.split(r"[^a-z0-9]+", str(text or "").lower()):
        if not w or w in STOP:
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def _keyword_words(phrase):
    p = str(phrase or "").strip()
    if len(p) >= 2 and ((p[0] == "[" and p[-1] == "]") or (p[0] == '"' and p[-1] == '"')):
        p = p[1:-1]
    return words(p)


# ------------------------------------------------------------------ page

class _Text(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.description, self.headings, self.body = [], [], [], []
        self._skip = 0
        self._in = []
        self._size = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip += 1
        elif tag == "meta":
            a = {k.lower(): (v or "") for k, v in attrs if k}
            if a.get("name", "").lower() in ("description", "keywords") or \
                    a.get("property", "").lower() in ("og:description", "og:title"):
                self._add(self.description, a.get("content", ""))
        if tag in ("title", "h1", "h2", "h3"):
            self._in.append(tag)

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag in ("title", "h1", "h2", "h3") and tag in self._in:
            while self._in and self._in.pop() != tag:
                pass

    def handle_data(self, data):
        if self._skip:
            return
        if self._in and self._in[-1] == "title":
            self._add(self.title, data)
        elif self._in:
            self._add(self.headings, data)
        else:
            self._add(self.body, data)

    def _add(self, bucket, text):
        text = " ".join(str(text).split())
        if not text or self._size >= MAX_TEXT:
            return
        text = text[:MAX_TEXT - self._size]
        self._size += len(text)
        bucket.append(text)


def extract(page_html):
    """{title, description, headings, text} from a page. Scripts and styles are skipped."""
    p = _Text()
    try:
        p.feed(str(page_html or "")[: MAX_PAGE_BYTES * 2])
        p.close()
    except Exception:  # noqa: BLE001 - a broken page still gives what was read before the break
        pass
    return {"title": " ".join(p.title), "description": " ".join(p.description),
            "headings": " ".join(p.headings), "text": " ".join(p.body)}


def _url_words(url):
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    labels = host.split(".")[:-1] if "." in host else [host]
    return words(" ".join(labels) + " " + parts.path)


# ------------------------------------------------------------------ scoring

def _idf(lib):
    cache = getattr(lib, "_match_idf", None)
    if cache is not None:
        return cache
    df, n = {}, 0
    for cid in lib.ids():
        raw = lib.raw(cid) or {}
        n += 1
        for w in set(words(raw.get("name", ""))):
            df[w] = df.get(w, 0) + 1
    idf = {w: math.log(1 + n / c) for w, c in df.items()}
    try:
        lib._match_idf = idf   # noqa: SLF001 - computed once per loaded library
    except AttributeError:
        pass
    return idf


def score(category_raw, page_words, idf):
    """Similarity 0 to 1 of one library category (raw export record) to a page's word set."""
    pos = category_raw.get("pos") or []
    kws = [k for k in (_keyword_words(p) for p in pos) if k]
    cov = sum(1 for k in kws if all(w in page_words for w in k)) / len(kws) if kws else 0.0
    name = list(dict.fromkeys(words(category_raw.get("name", ""))))
    if name:
        total = sum(idf.get(w, 1.0) for w in name)
        found = sum(idf.get(w, 1.0) for w in name if w in page_words)
        nm = found / total if total else 0.0
    else:
        nm = 0.0
    return round(0.5 * cov + 0.5 * nm, 3)


def suggest(lib, page, url="", limit=TOP, threshold=MIN_SIMILARITY):
    """Ranked suggestions [{rank, id, sim, name, path, selectable, ready}].

    `page` is extract()'s dict or plain text. Only categories with positive
    keywords are scored (a category without keywords has nothing to build).
    Order: similarity, then ready (selectable) first, then the deeper (more
    specific) category, then name.
    """
    if isinstance(page, dict):
        text = " ".join(str(page.get(k, "")) for k in ("title", "description", "headings", "text"))
    else:
        text = str(page or "")
    page_words = set(words(text)) | set(_url_words(url))
    if not page_words:
        return []
    idf = _idf(lib)
    rows = []
    for cid in lib.ids():
        raw = lib.raw(cid) or {}
        if not raw.get("pos"):
            continue
        s = score(raw, page_words, idf)
        if s >= threshold:
            path = list(raw.get("path") or [raw.get("name", "")])
            ready = bool(raw.get("selectable"))
            rows.append((-s, not ready, -len(path), str(raw.get("name", "")).lower(), cid, s, path, raw))
    rows.sort(key=lambda r: r[:4])
    out = []
    for i, r in enumerate(rows[: max(0, int(limit))], 1):
        raw = r[7]
        out.append({"rank": i, "id": r[4], "sim": r[5], "name": raw.get("name", ""), "path": r[6],
                    "selectable": bool(raw.get("selectable")), "ready": bool(raw.get("selectable")) and bool(raw.get("pos"))})
    return out


# ------------------------------------------------------------------ fetch

NAT64 = ipaddress.ip_network("64:ff9b::/96")
IPV4_COMPAT = ipaddress.ip_network("::/96")


def _public(ip_text):
    ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.teredo is not None or ip in IPV4_COMPAT:
            return False   # review R321-2: old IPv4 compatible form, never a real website
        if ip in NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)   # review R321-2: NAT64 carries an IPv4 inside
        else:
            mapped = ip.ipv4_mapped or ip.sixtofour
            if mapped is not None:
                ip = mapped
    return ip.is_global and not ip.is_multicast


def _resolve(host, port, resolver):
    try:
        infos = resolver(host, port, 0, socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        raise FetchError("The website's address could not be found.") from None
    ips = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise FetchError("The website's address could not be found.")
    if not all(_public(ip) for ip in ips):
        raise FetchError("The website points at a private address, so it was not read.")
    return ips[0]


def _expire(conn, expired):
    expired.append(True)
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _Pinned(http.client.HTTPConnection):
    """Connects to the address we checked, not to a fresh lookup (no DNS rebinding)."""

    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedTLS(_Pinned):
    def connect(self):
        raw = socket.create_connection((self._ip, self.port), self.timeout)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)


def check_url(url):
    """(scheme, host, port, path) for a website we may read, else FetchError."""
    u = str(url or "").strip()
    try:
        parts = urllib.parse.urlsplit(u)
        port = parts.port
    except ValueError:
        raise FetchError("The website address is not valid.") from None
    scheme = parts.scheme.lower()
    if scheme not in PORTS or not parts.hostname:
        raise FetchError("The website must start with http:// or https://.")
    if parts.username is not None or parts.password is not None:
        raise FetchError("The website address must not hold a user name or password.")
    if port is not None and port not in (80, 443):
        raise FetchError("Only websites on the normal ports (80 and 443) are read.")
    host = parts.hostname.lower()
    try:
        host = host.encode("idna").decode("ascii")   # review R321-4: a name with accents travels as punycode
    except UnicodeError:
        raise FetchError("The website's name is not valid.") from None
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        raise FetchError("Enter the website's name, not a numeric address.")
    except ValueError:
        pass
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return scheme, host, port or PORTS[scheme], path


def fetch(url, *, resolver=socket.getaddrinfo, timeout=FETCH_TIMEOUT, deadline=FETCH_DEADLINE,
          max_bytes=MAX_PAGE_BYTES, max_redirects=MAX_REDIRECTS, connect=None):
    """The page's HTML as text. Public addresses only; FetchError with a plain message otherwise.

    `connect(scheme, host, ip, port, timeout)` returns an http.client style
    connection; tests pass a fake one so no network is used."""
    end = time.monotonic() + deadline
    seen = 0
    while True:
        scheme, host, port, path = check_url(url)
        ip = _resolve(host, port, resolver)
        left = end - time.monotonic()
        if left <= 0:
            raise FetchError("The website took too long to answer.")
        if connect is not None:
            conn = connect(scheme, host, ip, port, min(timeout, left))
        else:
            cls = _PinnedTLS if scheme == "https" else _Pinned
            conn = cls(host, ip, port, min(timeout, left))
        # Review R321-1: a site that trickles one byte at a time resets the
        # socket timeout on every byte, so a timer closes the socket when the
        # overall deadline passes, wherever the read is.
        expired = []
        timer = threading.Timer(max(0.0, end - time.monotonic()), _expire, args=(conn, expired))
        timer.daemon = True
        timer.start()
        try:
            try:
                conn.request("GET", path, headers={"Host": host if port == PORTS[scheme] else f"{host}:{port}",
                                                   "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml",
                                                   "Accept-Encoding": "identity", "Connection": "close"})
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException, ssl.SSLError, UnicodeError, ValueError):
                if expired:
                    raise FetchError("The website took too long to answer.") from None
                raise FetchError("The website could not be reached.") from None
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location") or ""
                seen += 1
                if not loc or seen > max_redirects:
                    raise FetchError("The website redirects too many times.")
                try:
                    url = urllib.parse.urljoin(f"{scheme}://{host}{'' if port == PORTS[scheme] else ':' + str(port)}{path}", loc)
                except ValueError:
                    raise FetchError("The website redirects to an address that is not valid.") from None   # R321-5
                continue
            if resp.status != 200:
                raise FetchError(f"The website answered with status {int(resp.status)}.")
            ctype = (resp.getheader("Content-Type") or "").lower()
            if ctype and "html" not in ctype:
                raise FetchError("The website did not return a web page.")
            chunks, size = [], 0
            while True:
                if time.monotonic() > end:
                    raise FetchError("The website took too long to answer.")
                try:
                    chunk = resp.read(65536)
                except (OSError, http.client.HTTPException, ssl.SSLError, ValueError):
                    if expired:
                        raise FetchError("The website took too long to answer.") from None
                    raise FetchError("The website could not be read.") from None
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size >= max_bytes:
                    break   # the first megabyte holds the title, headings and most of the text
            if expired:
                raise FetchError("The website took too long to answer.")
            data = b"".join(chunks)[:max_bytes]
            m = re.search(r"charset=([a-z0-9_\-]+)", ctype)
            enc = m.group(1) if m else "utf-8"
            try:
                return data.decode(enc, errors="replace")
            except (LookupError, UnicodeError):   # review R321-3: "undefined", "idna" and other odd names
                return data.decode("utf-8", errors="replace")
        finally:
            timer.cancel()
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
