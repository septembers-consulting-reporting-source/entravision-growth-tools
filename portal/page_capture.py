"""Fetch the landing page the ad actually points at, and say how it went.

Round 82 (Jefe): "it should already know the final url based on what the ad is
pointing to as well why do i need to put that and that includes the landing
page text."

He is right on both counts, and the second one improves the honesty rather than
costing it. Until now the page text was typed in by a person and recorded as
"user supplied, not a verified capture", which was the truthful label for what
it was. A fetch that records the URL requested, the URL it ended on, the status
Google's own user would have got, the byte count and a hash of the body is
strictly MORE checkable than a paste. So the paste stays as the fallback, with
its old label, and a real capture says what it really is.

A server that fetches a URL somebody hands it is a server that can be pointed
at the inside of its own network. So this refuses anything that is not public
https, follows redirects itself one at a time so that every hop is checked
rather than only the first, and caps what it will read.
"""
import hashlib
import html
import ipaddress
import re
import socket
import ssl
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

MAX_BYTES = 2_000_000
MAX_HOPS = 5
TIMEOUT = (5, 15)
AGENT = ('Mozilla/5.0 (compatible; SeptemberReporting/1.0; '
         '+https://reports.septembersconsulting.com)')

BLOCKED_SUFFIX = ('.local', '.internal', '.localdomain', '.lan')


class CaptureRefused(ValueError):
    """The page was not fetched, and the reason is the message."""


def _public(host):
    """Every address this name resolves to has to be a public one.

    Checking the name is not enough and checking one address is not enough: a
    name can resolve to a public address and a private one, and a fetch that
    takes whichever came first is a fetch that can be steered.
    """
    if not host:
        raise CaptureRefused('That URL has no host.')
    low = host.lower().rstrip('.')
    if low == 'localhost' or low.endswith(BLOCKED_SUFFIX):
        raise CaptureRefused('That host is not on the public internet.')
    try:
        found = socket.getaddrinfo(low, None)
    except socket.gaierror as exc:
        raise CaptureRefused(f'That host did not resolve ({exc.strerror or exc}).')
    if not found:
        raise CaptureRefused('That host has no usable addresses.')
    for entry in found:
        address = ipaddress.ip_address(entry[4][0])
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_reserved or address.is_multicast
                or address.is_unspecified):
            raise CaptureRefused('That host resolves to an address inside a '
                                 'private network, so it was not fetched.')
    return low


def normalise(url):
    parts = urlsplit(str(url or '').strip())
    if parts.scheme != 'https':
        raise CaptureRefused('Only https pages are fetched. An http page would '
                             'be read over a connection nobody can vouch for.')
    if parts.username or parts.password or parts.port not in (None,443):
        raise CaptureRefused('URLs with credentials or nonstandard ports are not fetched.')
    _public(parts.hostname)
    return urlunsplit((parts.scheme, parts.netloc, parts.path or '/',
                       parts.query, ''))


class _PinnedSession:
    """Connect to the validated IP while retaining the original TLS identity."""
    def get(self, url, *, timeout, allow_redirects, stream, headers):
        import urllib3
        parts = urlsplit(url)
        host = parts.hostname
        addresses = socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses):
            raise CaptureRefused('Connection address is not public.')
        pool = urllib3.HTTPSConnectionPool(addresses[0][4][0],443,
                    server_hostname=host,assert_hostname=host,
                    ssl_context=ssl.create_default_context(),maxsize=1)
        try:
            raw = pool.urlopen('GET',urlunsplit(('', '', parts.path or '/',parts.query,'')),
                    headers={**headers,'Host':host},redirect=False,retries=False,
                    preload_content=False,timeout=urllib3.Timeout(connect=timeout[0],read=timeout[1]))
        except Exception:
            pool.close()
            raise
        class Response:
            status_code = raw.status
            headers = raw.headers
            encoding = 'utf-8'
            def iter_content(self, size):
                yield from raw.stream(size,decode_content=True)
            def close(self):
                raw.close()
                pool.close()
        return Response()


def _charset(response):
    """The charset the page's own Content-Type names, when Python knows it;
    otherwise what the response says, otherwise UTF-8."""
    import codecs
    for part in str(response.headers.get('Content-Type') or '').split(';')[1:]:
        name, _, value = part.partition('=')
        if name.strip().lower() == 'charset':
            try:
                return codecs.lookup(value.strip().strip('"\'')).name
            except LookupError:
                break
    return getattr(response, 'encoding', None) or 'utf-8'


def fetch(url, session=None):
    """The page, or a refusal naming what stopped it.

    Redirects are followed by hand so that each hop is checked the same way the
    first one was. A redirect into a private address is the exact trick this is
    guarding against, and requests would have followed it silently.
    """
    import requests
    session = session or _PinnedSession()
    seen = []
    target = normalise(url)
    for _ in range(MAX_HOPS):
        seen.append(target)
        try:
            response = session.get(
                target, timeout=TIMEOUT, allow_redirects=False, stream=True,
                headers={'User-Agent': AGENT,
                         'Accept': 'text/html,application/xhtml+xml'})
        except Exception as exc:                     # noqa: BLE001
            raise CaptureRefused(f'The page did not answer ({type(exc).__name__}).')
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get('Location') or ''
            response.close()
            if not location:
                raise CaptureRefused('The page redirected without saying where.')
            target = normalise(requests.compat.urljoin(target, location))
            continue
        kind = (response.headers.get('Content-Type') or '').split(';')[0].strip()
        if response.status_code >= 400:
            response.close()
            raise CaptureRefused(f'The page answered {response.status_code}. '
                                 'That is what a visitor would have got.')
        if kind and not kind.startswith(('text/html', 'application/xhtml')):
            response.close()
            raise CaptureRefused(f'That URL returned {kind}, not a web page.')
        body = b''
        try:
            for chunk in response.iter_content(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    break
        except Exception as exc:                     # noqa: BLE001
            raise CaptureRefused(f'The page stopped answering part way ({type(exc).__name__}).')
        finally:
            response.close()
        raw = body[:MAX_BYTES].decode(_charset(response), 'replace')
        return {
            'url': seen[0], 'final_url': target, 'redirects': seen[1:],
            'status': response.status_code, 'content_type': kind,
            'bytes': len(body), 'truncated': len(body) > MAX_BYTES,
            'html': raw, 'text': visible_text(raw),
            'fetched_at': datetime.now(timezone.utc).isoformat(),
            'hash': hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16],
            'source': 'Fetched by September from the ad’s own final URL.',
        }
    raise CaptureRefused('That URL redirected more than %d times.' % MAX_HOPS)


_DROP = re.compile(r'<(script|style|noscript|template|svg)\b.*?</\1\s*>',
                   re.S | re.I)
_BREAK = re.compile(r'</(p|div|h[1-6]|li|tr|section|article|header|footer|'
                    r'button|label|option)\s*>|<br\s*/?>', re.I)
_TAG = re.compile(r'<[^>]+>')


def visible_text(raw):
    """What a reader would see, roughly, with the block structure kept.

    Rough on purpose. This is evidence for a person and for an analysis that
    quotes it, not a rendering engine, and a paragraph boundary matters more
    here than perfect fidelity.
    """
    body = _DROP.sub(' ', str(raw or ''))
    body = _BREAK.sub('\n', body)
    body = _TAG.sub(' ', body)
    body = html.unescape(body)
    lines = [re.sub(r'[ \t\xa0]+', ' ', line).strip() for line in body.split('\n')]
    return '\n'.join(line for line in lines if line)[:60000]
