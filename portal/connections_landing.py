"""The connections landing (round 126): where the free trial ends, and where
an agency comes back to connect more.

Jefe, 2026-09-26: "i dont need the /signin at all once someone does free
trial all the available connections should just show and as they are
connecting clients, accounts etc data populates". Asked how, he chose
"Every connection, clients made as they connect".

So step five no longer asks for a client's name before anything can happen.
It shows every platform. Signing in to Google or Meta once lists every ad
account and property that sign in can read; each one ticked becomes a client
of its own (named after the account, renamed in the same form if wanted), or
joins another account chosen in the same form (a GA4 property with the Google
Ads account it measures), or an existing client that has no connection on
that platform yet. Each new connection starts its first read at once, and the
page lists the clients with what has been read so far.

Round 127 (Jefe: "if i connect google accounts and meta accounts will it
create mutliple new clients even if one is the same?"): the per platform
pickers are gone. Google and Meta are signed in first, then one screen
proposes every client with all its accounts, grouped by the website each one
sends people to (connection_match.py). This module draws the landing and
that screen; app.py does the sign ins, the writes and the first reads.

Round 129 (Jefe, from TapClicks: "This should be the same across the board"):
the combined screen is replaced by each platform's Assignments page
(assignments.py). A sign in is kept as the agency's connection, every account
it reads is listed by its on platform name, an account named exactly like a
client joins it, and the rest are assigned there. The landing links to those
pages and says how many accounts wait.
"""
from __future__ import annotations

from urllib.parse import quote
import re

# key, label, monogram, colour, how it connects, what it is for.
#   google: the one Google sign in on this page (Google Ads and Analytics)
#   meta:   the Meta sign in on this page
#   client: connected from inside a client (a store domain, a channel)
#   google_rides: comes with the Google sign in, attached per client
PLATFORMS = (
    ("gads", "Google Ads", "GA", "#3F83E8", "google", "Search, Performance Max and YouTube spend and results."),
    ("ga4", "Google Analytics 4", "G4", "#B35600", "google", "What visitors did on the site after the click."),
    ("meta", "Meta Ads", "M", "#3B5FCE", "meta", "Facebook and Instagram spend, results and creative."),
    # Round 149: Microsoft Ads, the same card as Google Ads. Microsoft accepts
    # a Microsoft or a Google sign in for the same accounts, so it offers both.
    ("msads", "Microsoft Ads", "MS", "#00809D", "msads", "Bing search and Microsoft Audience spend and results."),
    ("gtm", "Tag Manager", "TM", "#2A7F7F", "google_rides",
     "Read only: how each conversion is built. Chosen inside a client after Google connects."),
    ("shopify", "Shopify", "S", "#467F36", "client", "Orders and revenue, from the store's own records."),
    ("youtube", "YouTube", "YT", "#C0392B", "client", "The channel that receives video uploads."),
)
MAX_NAME = 60


def clean_name(raw) -> str:
    text = re.sub(r"[\x00-\x1f<>]", "", str(raw or "")).strip()
    return re.sub(r"\s+", " ", text)[:MAX_NAME]


def gads_digits(value) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def gads_fmt(value) -> str:
    d = gads_digits(value)
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else d


def meta_id(value) -> str:
    """Meta ad accounts as the rest of the platform stores them: act_<digits>."""
    d = re.sub(r"[^0-9]", "", str(value or ""))
    return f"act_{d}" if d else ""


def _tile(esc, key, letters, color, logos) -> str:
    fn = (logos or {}).get(key)
    if fn:
        return f"<span class='ob-conn-tile'><img src='/static/logos/{esc(fn, quote=True)}' alt=''></span>"
    return f"<span class='ob-conn-tile' style='background:{color}'>{esc(letters)}</span>"


_GONE = ("never_connected", "revoked")
# The platform blocks a client record connects through, and each one's account
# field (round 149: Microsoft Ads' msads.account_id).
LINKED = (("gads", "customer_id"), ("ga4", "property_id"), ("meta", "ad_account_id"), ("msads", "account_id"))


def _live(block: dict, field: str) -> str:
    """The account a platform block reads, when it is a connection at all:
    an account recorded and not marked never connected or revoked."""
    block = block or {}
    return "" if str(block.get("status") or "") in _GONE else str(block.get(field) or "")


def connected_counts(clients) -> dict:
    """{platform: number of clients connected on it}, from the raw client
    documents' platform blocks."""
    out = {k: 0 for k, *_ in PLATFORMS}
    for c in clients or []:
        for key, field in LINKED:
            if _live(c.get(key), field):
                out[key] += 1
        if (c.get("shopify") or {}).get("shop"):
            out["shopify"] += 1
        if str((c.get("youtube") or {}).get("status") or "") == "connected":
            out["youtube"] += 1
        if (c.get("gtm") or {}).get("public_id"):
            out["gtm"] += 1
    return out


def client_links(c) -> list[tuple[str, str]]:
    """[(platform, account)] a raw client document is connected to."""
    out = []
    for key, field in LINKED:
        v = _live(c.get(key), field)
        if v:
            out.append((key, v))
    if (c.get("shopify") or {}).get("shop"):
        out.append(("shopify", str(c["shopify"]["shop"])))
    return out


PLATFORM_OF_REPORT = {"gads": "gads", "meta": "meta", "ga4": "ga4", "overview": "ga4", "shopify": "shopify",
                      "msads": "msads"}


def read_state(links, latest: dict | None, connected_at: dict, now) -> list[tuple[str, str, str]]:
    """[(platform, words, tone)] for each connection of one client: what has
    collection activity, not completeness. `latest` is {platform: end date
    of latest nonfailed entry for the current account}, or None when it
    could not be checked. The legacy connected_at/now arguments are kept
    for callers; a connection timestamp never proves a running job."""
    out = []
    for plat, _acct in links:
        if latest is None:
            out.append((plat, "cannot check right now", "wait"))
            continue
        day = latest.get(plat)
        if day:
            # Round 127: the latest read's last day, said as a date. It is
            # not a claim that every day before it was read (Codex R126-09);
            # the client's own pages say that.
            out.append((plat, f"latest read reaches {_day(day, now)}", "seen"))
            continue
        out.append((plat, "waiting for its first read", "wait"))
    return out


def _day(iso: str, now=None) -> str:
    """"Sep 24", with the year when it is not the year of `now` (round 142c:
    the caller's clock, not the machine's, so a page and its test agree)."""
    import datetime as dt
    try:
        d = dt.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return str(iso)
    year = now.year if isinstance(now, (dt.date, dt.datetime)) else dt.date.today().year
    return f"{d:%b} {d.day}" + ("" if d.year == year else f", {d.year}")


LABEL = {k: label for k, label, *_ in PLATFORMS}


def connection_label(plat: str, acct: str) -> str:
    """How the landing names one connection, the same on the page and in the
    status the page polls (round 127: the polled rows used to show raw ids)."""
    if plat == "gads":
        return f"Google Ads {gads_fmt(acct)}"
    if plat == "ga4":
        return f"Analytics {acct}"
    if plat == "meta":
        return f"Meta {meta_id(acct)}"
    if plat == "msads":
        return f"Microsoft Ads {re.sub(r'[^0-9]', '', str(acct or ''))}"
    return f"{LABEL.get(plat, plat)} {acct}"


def page(esc, *, oid: str, clients, counts: dict, states: dict, token: str, msg: str = "", tone: str = "info",
         logos=None, blocked: bool = False, workspace_href: str = "", can_connect: bool = True,
         keyfor=lambda slug: "", funnel: bool = False, accounts: dict | None = None,
         families: dict | None = None, client_base: str = "", extra_cards: str = "") -> str:
    """The landing's content. `states` is {slug: read_state(...)};
    `accounts` is {platform: {"all": n, "unassigned": n}} from the recorded
    accounts, None when they could not be read; `families` is {"google": n,
    "meta": n} connections kept (round 129). `client_base` (round 146) is
    where a client's name leads, its slug appended: the client's page in admin
    with its connections; without it, the client's own dashboard.
    `extra_cards` (round 303) is drawn last in the grid: the agency's custom
    connectors card (custom_connectors.card)."""
    families = families or {}
    note = ""
    if msg:
        cls = "ob-err" if tone == "bad" else "ob-callout"
        note = f"<p class='{cls}' role='status'>{esc(msg)}</p>"
    cards = ""
    q = "?from=trial" if funnel else ""
    for key, label, letters, color, how, blurb in PLATFORMS:
        n = counts.get(key) or 0
        state = (f"<span data-connection-count='{key}' class='ob-state'>{n} client{'s' if n != 1 else ''} connected</span>" if n else
                 f"<span data-connection-count='{key}' class='ob-state ob-none'>Not connected yet</span>")
        if how in ("google", "meta", "msads"):
            fam_n = families.get(how) or 0
            found = (accounts or {}).get(key)
            noun = {"gads": ("account", "accounts"), "ga4": ("property", "properties"),
                    "meta": ("ad account", "ad accounts"), "msads": ("account", "accounts")}[key]
            if found is not None and fam_n:
                state += (f"<span class='ob-state ob-found'>{found['all']} {noun[0] if found['all'] == 1 else noun[1]}"
                          f" found, {found['unassigned']} unassigned</span>")
            what = {"google": "Sign in to Google", "meta": "Sign in to Meta",
                    "msads": "Sign in with Microsoft"}[how]
            if blocked:
                act = "<a class='ob-go' href='/trial/confirm'>Add a card to connect</a>"
            elif not can_connect:
                act = "<p>Connecting accounts needs Admin access in this workspace.</p>"
            elif fam_n:
                act = (f"<a class='ob-go' href='/org/{esc(oid, quote=True)}/data/{key}{q}'>Open assignments</a>")
            else:
                act = (f"<form method='post' action='/org/{esc(oid, quote=True)}/connect/{how}' data-turbo='false'>"
                       f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                       + ("<input type='hidden' name='from' value='trial'>" if funnel else "")
                       + f"<button class='ob-go' type='submit'>{what}</button></form>")
                if how == "msads":
                    # Microsoft Ads users may sign in with a Google account.
                    act += (f"<form method='post' action='/org/{esc(oid, quote=True)}/connect/msads/google' "
                            f"data-turbo='false'><input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                            + ("<input type='hidden' name='from' value='trial'>" if funnel else "")
                            + "<button class='ob-secondary' type='submit'>Sign in with Google</button></form>")
            if key == "ga4":
                blurb += " Uses the same Google sign in as Google Ads."
        elif how == "google_rides":
            act = "<p>Comes with the Google sign in.</p>"
        else:
            act = ("<p>Connected from a client&rsquo;s Connections tab.</p>" if clients else
                   "<p>Available inside a client once one exists.</p>")
        cards += (f"<section class='ob-conn'><div class='ob-conn-head'>{_tile(esc, key, letters, color, logos)}"
                  f"<h2>{esc(label)}</h2></div><p>{esc(blurb)}</p>{state}{act}</section>")
    rows = ""
    for c in sorted(clients or [], key=lambda d: str(d.get("name") or d.get("slug") or "").lower()):
        slug = str(c.get("slug") or "")
        links = client_links(c)
        conn = "".join(f"<div>{esc(connection_label(p, a))}</div>" for p, a in links) or \
            "<small>Nothing connected yet</small>"
        data = "".join(f"<div class='ob-{tone_}'>{esc(LABEL.get(p, p))}: {esc(words)}</div>"
                       for p, words, tone_ in states.get(slug, [])) or "<small>Starts with the first connection</small>"
        href = (client_base + quote(slug, safe="")) if client_base else f"/c/{slug}{keyfor(slug)}"
        rows += (f"<tr data-connection-client='{esc(slug, quote=True)}'><td><a href='{esc(href, quote=True)}'>"
                 f"{esc(str(c.get('name') or slug))}</a></td><td>{conn}</td><td>{data}</td></tr>")
    waiting = any(t == "wait" for st in states.values() for _p, _w, t in st)
    table = ("<h2>Your clients</h2><div class='ob-scroll'><table class='ob-clients'><thead><tr><th scope='col'>Client"
             "</th><th scope='col'>Connected</th><th scope='col'>Data</th></tr></thead>"
             "<tbody data-connection-rows" + (f" data-client-base='{esc(client_base, quote=True)}'" if client_base else "")
             + f">{rows}</tbody></table></div>"
             f"<div class='ob-status' data-connection-status-url='/org/{esc(oid, quote=True)}/connections/status'"
             f" data-waiting='{'1' if waiting else '0'}'>"
             "<button type='button' class='ob-secondary' data-check-connections>Check now</button> "
             "<span class='ob-note' role='status' data-connection-notice>"
             + ("Updates here every 30 seconds while a first read is outstanding." if waiting else
                "Every connection has been read at least once.")
             + "</span></div><p class='ob-note'>Each line is the latest read of that account. Whether every day "
               "and report is in is on the client&rsquo;s own pages.</p>") if rows else (
        "<div class='ob-callout'>No clients yet. Sign in to Google, Meta or Microsoft above: each platform&rsquo;s "
        "Assignments page lists every account the sign in can read. An account named exactly like a client joins "
        "it; make a client for each of the rest, or assign them to one, and its data fills in here as each read "
        "finishes.</div>")
    back = (f"<p><a class='ob-primary' href='{esc(workspace_href, quote=True)}'>Open your workspace</a></p>"
            if workspace_href and rows else "")
    return ("<p class='ob-kicker'>Connections</p><h1>Connect your accounts.</h1>"
            "<p class='ob-sub'>Sign in to Google, Meta and Microsoft once each. Every account they can read is listed on its "
            "platform&rsquo;s Assignments page: an account named exactly like a client joins it, and you assign the "
            "rest or make a new client. Seats and client workspaces are free.</p>" + note
            + f"<div class='ob-conn-grid'>{cards}{extra_cards}</div>" + table + back)
