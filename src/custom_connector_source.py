"""Guarded fetch of a pasted CSV link for a custom connector (P1a.2).

Only a public https link to a file that is not a Google file is
accepted (Google Sheets come only from the agency's connected Google
account, Jefe Oct 11). Every hop of a redirect is checked again, and
an address inside a private, loopback, link local or cloud metadata
range is refused, so a pasted link can never reach our own services.

The network is injected so tests never go online:
    resolve(host) -> list of IP address strings
    open_url(url, headers, timeout, ips) -> response with .status,
        .headers (dict like), .read(n), .close(); it connects only to
        the checked ips (default_open pins them), so a second DNS
        answer can never move the request inside
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.parse

MAX_BYTES = 12 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT = 20

_GOOGLE = ("google.com", "googleusercontent.com", "googleapis.com",
           "goo.gl", "g.co")
# Public names that can still route to our own Google Cloud services.
_OURS = ("run.app", "cloudfunctions.net", "appspot.com", "cloud.goog",
         "internal", "local", "localhost", "septembersconsulting.com")
DEADLINE = 60
_TYPES = ("text/csv", "text/plain", "application/csv",
          "application/octet-stream", "application/vnd.ms-excel",
          "text/comma-separated-values")
_META = {ipaddress.ip_address("169.254.169.254"),
         ipaddress.ip_address("fd00:ec2::254")}


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class Refused(ValueError):
    """A plain sentence safe to show the person who pasted the link."""


def _under(host, names):
    host = host.lower().rstrip(".")
    return any(host == g or host.endswith("." + g) for g in names)


def _host_is_google(host):
    return _under(host, _GOOGLE)


def _ip_ok(ip):
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address):
        if a.ipv4_mapped:
            a = a.ipv4_mapped
        elif a.sixtofour or a.teredo or a in _NAT64:
            return False
    return not (a in _META or a.is_private or a.is_loopback or a.is_link_local
                or a.is_multicast or a.is_reserved or a.is_unspecified
                or not a.is_global)


def default_resolve(host):
    return sorted({ai[4][0] for ai in socket.getaddrinfo(host, 443)})


def check_url(url, resolve=default_resolve):
    """Return (parsed url, checked ips) when it may be fetched, else raise Refused."""
    try:
        u = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        raise Refused("That link could not be read.")
    if u.scheme != "https":
        raise Refused("Use a link that starts with https.")
    if u.username or u.password:
        raise Refused("Links with a sign in inside them are not accepted.")
    host = (u.hostname or "").strip()
    if not host:
        raise Refused("That link has no address.")
    if u.port not in (None, 443):
        raise Refused("Links on a custom port are not accepted.")
    if _under(host, _OURS):
        raise Refused("That address is not on the public internet.")
    if _host_is_google(host):
        raise Refused("For a Google Sheet, connect the agency's Google account "
                      "and pick the sheet there.")
    try:
        ipaddress.ip_address(host.split("%")[0])
        is_number = True
    except ValueError:
        is_number = False
    if is_number:
        raise Refused("Use a link with a web address, not a number address.")
    try:
        ips = resolve(host)
    except OSError:
        raise Refused("That address could not be found.")
    if not ips or not all(_ip_ok(ip) for ip in ips):
        raise Refused("That address is not on the public internet.")
    return u, list(ips)


def _read_capped(resp, max_bytes, deadline, clock):
    parts, size = [], 0
    read = getattr(resp, "read1", None) or resp.read  # read1 returns what has arrived
    while True:
        if clock() > deadline:
            raise Refused("That file took too long to download.")
        try:
            chunk = read(min(65536, max_bytes + 1 - size))
        except (OSError, http.client.HTTPException):
            raise Refused("The download stopped part way.")
        if not chunk:
            return b"".join(parts)
        parts.append(chunk)
        size += len(chunk)
        if size > max_bytes:
            raise Refused("That file is larger than 12 MB.")


def fetch_csv(url, resolve=default_resolve, open_url=None, max_bytes=MAX_BYTES,
              clock=None):
    """Fetch the file behind a pasted link. Returns (bytes, final url).

    The address is resolved and checked before each hop, and the
    opener connects only to those checked addresses and never follows
    redirects itself."""
    if open_url is None:
        open_url = default_open
    if clock is None:
        import time
        clock = time.monotonic
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _, ips = check_url(current, resolve)
        try:
            resp = open_url(current, {"User-Agent": "EntravisionGrowthTools/1"}, TIMEOUT, ips)
        except (OSError, http.client.HTTPException):
            raise Refused("That link could not be reached securely.")
        try:
            status = int(getattr(resp, "status", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                loc = (resp.headers.get("Location") or "").strip()
                if not loc:
                    raise Refused("The link moved without saying where.")
                current = urllib.parse.urljoin(current, loc)
                continue
            if status != 200:
                raise Refused(f"The link answered with an error ({status}).")
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype not in _TYPES:
                raise Refused("That link does not point to a CSV file.")
            size = resp.headers.get("Content-Length")
            if size and str(size).isdigit() and int(size) > max_bytes:
                raise Refused("That file is larger than 12 MB.")
            data = _read_capped(resp, max_bytes, clock() + DEADLINE, clock)
            return data, current
        finally:
            try:
                resp.close()
            except Exception:
                pass
    raise Refused("The link moved too many times.")


class _PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a host name, connected only to an address already checked.
    The certificate is still verified against the host name."""

    def __init__(self, host, ip, timeout):
        super().__init__(host, 443, timeout=timeout,
                         context=ssl.create_default_context())
        self._pinned_ip = ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def default_open(url, headers, timeout, ips):
    u = urllib.parse.urlsplit(url)
    conn = _PinnedHTTPS(u.hostname, ips[0], timeout)
    path = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
    conn.request("GET", path, headers=dict(headers))
    resp = conn.getresponse()
    resp.headers = {k.title(): v for k, v in resp.getheaders()}
    real_close = resp.close

    def close():
        real_close()
        conn.close()
    resp.close = close
    return resp
