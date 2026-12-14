"""Website evidence and account keys (round 127, trimmed in round 129).

Round 127 built the combined connections screen here: every account a Google
and a Meta sign in could read, proposed as clients grouped by the website each
one sends people to. Round 129 replaced that screen with each platform's
Assignments page (assignments.py), on Jefe's rule: an account is matched to a
client only when its name is exactly the client's, anything else waits for a
person. What stays here is what the Assignments page still uses:

  * the website a link sends people to (site_of), from Google Ads final URLs,
    a GA4 web stream's address and the links in Meta ads, for the "same
    website as" suggestion, which is never a match. Shared services (a link to
    facebook.com, a Linktree, a form service) say nothing about a business; a
    store on a platform subdomain keeps its own subdomain; a business under a
    country registry word (alpha.co.id) is its own (round 128);
  * one account's identity on every page, the ledger's own normalisation
    (key), how the client record stores it (stored), and which accounts a
    client record reads (_client_keys).

No Flask here.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

try:
    import connections_landing as landing
except ImportError:  # the repo layout
    from portal import connections_landing as landing

LEDGER = ("gads", "meta", "msads")   # the platforms the account ledger holds (round 149: Microsoft Ads)

# A link to one of these says nothing about whose business it is.
SHARED = frozenset("""
facebook.com fb.com fb.me fb.watch instagram.com messenger.com m.me wa.me whatsapp.com threads.net
google.com goo.gl g.page g.co forms.gle youtube.com youtu.be googleusercontent.com
linktr.ee linkin.bio lnk.to lnk.bio beacons.ai bit.ly tinyurl.com t.co ow.ly rebrand.ly
calendly.com typeform.com jotform.com eventbrite.com zoom.us
apple.com tiktok.com twitter.com x.com linkedin.com pinterest.com snapchat.com reddit.com
amazon.com etsy.com ebay.com
""".split())
# Hosts that give each business its own subdomain: the subdomain is the site.
TENANT = ("myshopify.com", "squarespace.com", "wixsite.com", "webflow.io", "netlify.app", "vercel.app",
          "github.io", "carrd.co", "godaddysites.com", "square.site", "business.site", "weebly.com",
          "wordpress.com", "blogspot.com", "herokuapp.com", "pages.dev", "framer.website", "hs-sites.com",
          "myclickfunnels.com", "leadconnectorhq.com", "gohighlevel.com", "odoo.com", "ueniweb.com")
# Second level registry suffixes: acme.co.uk is acme's, not co.uk's.
TWO_LEVEL = frozenset("""
co.uk org.uk ac.uk gov.uk me.uk ltd.uk plc.uk com.au net.au org.au co.nz org.nz com.br com.mx co.jp
co.za com.sg com.hk co.in com.tr com.ar com.co co.il com.cn com.tw co.kr com.my com.ph com.pe com.ec
""".split())
# Round 128: the second labels country registries sell under (co.id, com.ua,
# or.jp, go.th, gob.mx): a domain under one is its own business's.
REGISTRY_WORDS = frozenset("""
co com net org gov gob gouv go ac edu or ne ltd plc mil nic sch info biz nom web firm gen ind int med
""".split())


def site_of(url) -> str:
    """The website a link sends people to, as one comparable name: acme.com
    for https://www.shop.acme.com/p?x=1, acme.myshopify.com for a store on
    Shopify's own domain, "" for a shared service, an address or nonsense."""
    raw = str(url or "").strip()
    if not raw or len(raw) > 2000:
        return ""
    # Round 128: a link in another scheme (mailto:, tel:, sms:) is not a
    # website; given the https:// a bare host gets, mailto:ads@acme.com would
    # have read as acme.com. A host with a port (acme.com:8080) still counts.
    if "://" not in raw and re.match(r"[A-Za-z][A-Za-z0-9+-]*:(?!//)", raw):
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in ("http", "https"):
            return ""
        host = (parsed.hostname or "").lower().strip(".")
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host or re.fullmatch(r"[0-9.]+|\[.*\]", host) or not re.fullmatch(r"[a-z0-9.-]+",
                                                                                                    host):
        return ""
    if any(host == s or host.endswith("." + s) for s in SHARED):
        return ""
    for suffix in TENANT:
        if host.endswith("." + suffix):
            return host.split(".")[-(suffix.count(".") + 2)] + "." + suffix
        if host == suffix:
            return ""
    labels = host.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in labels):
        return ""
    if len(labels) >= 3 and ".".join(labels[-2:]) in TWO_LEVEL:
        return ".".join(labels[-3:])
    # Round 128 (Codex R127-06, amended): under a two letter country suffix,
    # a second label that is a registry word (co, com, org, go, or, ne and the
    # rest) means the business is one level down: alpha.co.id and beta.co.id
    # are two businesses, not "co.id". Codex's counter kept the whole host for
    # every two letter suffix, which would have split app.acme.io from acme.io
    # and shop.acme.de from acme.de: the common case for the SaaS and Shopify
    # clients this screen is for. Not a public suffix list: a named heuristic.
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in REGISTRY_WORDS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def sites_from(urls, limit: int = 3) -> list[str]:
    """The sites a list of links points to, most frequent first."""
    count: dict[str, int] = {}
    for u in urls or []:
        s = site_of(u)
        if s:
            count[s] = count.get(s, 0) + 1
    return [s for s, _n in sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))][:limit]


def meta_creative_links(creative: dict) -> list[str]:
    """The destination links one Meta ad creative carries: a link ad's link, a
    video's call to action, a carousel's template, the object URL, and a
    dynamic creative's website URLs."""
    out = []
    if not isinstance(creative, dict):
        return out
    spec = creative.get("object_story_spec") or {}
    for path in (("link_data", "link"), ("template_data", "link")):
        v = spec.get(path[0]) or {}
        if isinstance(v, dict) and v.get(path[1]):
            out.append(str(v[path[1]]))
    link_data = spec.get("link_data") or {}
    for child in (link_data.get("child_attachments") or []) if isinstance(link_data, dict) else []:
        if isinstance(child, dict) and child.get("link"):
            out.append(str(child["link"]))
    video = spec.get("video_data") or {}
    cta = ((video.get("call_to_action") or {}).get("value") or {}) if isinstance(video, dict) else {}
    if isinstance(cta, dict) and cta.get("link"):
        out.append(str(cta["link"]))
    if creative.get("object_url"):
        out.append(str(creative["object_url"]))
    feed = creative.get("asset_feed_spec") or {}
    for item in (feed.get("link_urls") or []) if isinstance(feed, dict) else []:
        if isinstance(item, dict) and item.get("website_url"):
            out.append(str(item["website_url"]))
    return out


def google_ads_links(rows) -> list[str]:
    """Final URLs from Google Ads search rows (ads and asset groups)."""
    out = []
    for r in rows or []:
        for holder in ((r.get("adGroupAd") or {}).get("ad") or {}, r.get("assetGroup") or {}):
            for u in holder.get("finalUrls") or []:
                out.append(str(u))
    return out


# ---------------------------------------------------------------- accounts

def key(platform: str, account) -> str:
    """One account's identity on this screen, the ledger's own normalisation."""
    if platform == "gads":
        d = landing.gads_digits(account)
        return f"gads:{d}" if len(d) == 10 else ""
    if platform == "meta":
        d = re.sub(r"[^0-9]", "", str(account or ""))
        return f"meta:{d}" if d else ""
    if platform == "ga4":
        d = re.sub(r"[^0-9]", "", str(account or ""))
        return f"ga4:{d}" if d else ""
    if platform == "msads":
        # Round 149: the numeric AccountId every Microsoft call uses (the
        # account Number Microsoft shows people is display only).
        d = re.sub(r"[^0-9]", "", str(account or ""))
        return f"msads:{d}" if d else ""
    return ""


def stored(platform: str, account) -> str:
    """How the client record stores the account (what set_connection gets)."""
    if platform == "gads":
        return landing.gads_fmt(account)
    if platform == "meta":
        return landing.meta_id(account)
    return re.sub(r"[^0-9]", "", str(account or ""))


def _client_keys(c: dict) -> dict:
    """{platform: key} of the accounts a client record is connected to."""
    out = {}
    for plat, acct in landing.client_links(c):
        k = key(plat, acct)
        if k:
            out[plat] = k
    return out

