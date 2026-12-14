"""Assignments (round 129): every account an agency's sign ins can read,
listed per platform by the name it has on the platform, and the client it
belongs to.

Jefe, Sep 26 2026, from TapClicks at Entravision: each platform lists its
accounts by their on platform name, and the Assigned client column either
searches the agency's clients or opens "New Client" to make one; "This should
be the same across the board". His rule for duplicates, the one agencies are
told: "if the account name matches exactly with the client name it will auto
match if not then it will not; if something is matched incorrectly then the
client can fix on their end". He chose to replace round 127's combined screen
(grouped by website) with these pages; a shared website is only a suggestion.

The rules this module keeps:

  * A sign in is kept. The agency's Google and Meta sign ins are connections
    (orgs/<id>/connections), each named by who signed in, holding a pinned
    Secret Manager version. Every account a connection can read is recorded
    (orgs/<id>/accounts) with the day it was first seen, and the list is read
    again every day and on Fetch accounts now, so an account created in the
    agency's manager tomorrow shows up by itself, unassigned.
  * Exact names only. When an account is first seen it joins the one client
    of the agency whose name is the same, capitals and spacing aside. Two
    clients with that name, a client that already reads an account of that
    platform, or no such client: nothing is matched, and the row says why.
  * A person's choice is kept. Auto matching runs once, at first sight. An
    account someone assigned, reassigned or unassigned is never matched
    again by a later read.
  * The assignment is the client's own record. The table joins the recorded
    accounts with the agency's clients; there is no second copy of who reads
    what that could drift from the connections.
  * Round 130: one client, several accounts (Jefe's choice). Assigning a
    Google Ads account or Meta ad account to a client that already reads one
    adds it; unassigning takes off just that one. An account can also be
    connected by campaign, some campaigns to one client and others to
    another (campaign_split.py keeps those rules). A Google Analytics 4
    property stays one per client.

No Flask here: names, matching, the rows and the pages. app.py does the reads
and the writes.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

try:
    import connection_match as cm
    import connections_landing as landing
except ImportError:  # the repo layout
    from portal import connection_match as cm
    from portal import connections_landing as landing
from src.accounts import INVALID as UNREADABLE_ID  # round 131: a stored scope that cannot be read

PLATFORMS = {
    "gads": {"label": "Google Ads", "letters": "GA", "color": "#3F83E8", "family": "google",
             "noun": "account", "nouns": "accounts", "article": "an"},
    "ga4": {"label": "Google Analytics 4", "letters": "G4", "color": "#B35600", "family": "google",
            "noun": "property", "nouns": "properties", "article": "a"},
    "meta": {"label": "Meta Ads", "letters": "M", "color": "#3B5FCE", "family": "meta",
             "noun": "ad account", "nouns": "ad accounts", "article": "an"},
    # Round 149 (Jefe: the same blueprint as Google Ads, no deviation): a
    # Microsoft sign in (or a Google sign in to Microsoft Ads) is a connection
    # of the msads family, and its accounts are assigned here exactly like
    # Google Ads accounts, by account or by campaign.
    "msads": {"label": "Microsoft Ads", "letters": "MS", "color": "#00809D", "family": "msads",
              "noun": "account", "nouns": "accounts", "article": "an"},
}
FAMILY_PLATFORMS = {"google": ("gads", "ga4"), "meta": ("meta",), "msads": ("msads",)}
FAMILY_LABEL = {"google": "Google", "meta": "Meta", "msads": "Microsoft"}
FIELD = {"gads": "customer_id", "ga4": "property_id", "meta": "ad_account_id", "msads": "account_id"}
LEDGER = ("gads", "meta", "msads")  # the platforms the account ledger holds
PER_PAGE = (25, 50, 100)
DEFAULT_PER = 50
WAITING_FOR_CARD = "Exact names are matched on the first read after a card is on file"
STALE_DAYS = 3                     # unlisted this long: the connection may have lost it
REFRESH_HOURS = 20                 # a connection's list is read again after this long
TABS = (("overview", "Overview"), ("assignments", "Assignments"), ("connections", "Manage connections"))
SHOWS = (("all", "Show all"), ("unassigned", "Unassigned"), ("assigned", "Assigned"))


# ------------------------------------------------------------------ names and ids

def norm_name(value) -> str:
    """A name as the exact match rule compares it: capitals and spacing do
    not count; every other character does ("Nissan of Gilroy (D)" is not
    "Nissan of Gilroy")."""
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def connection_id(oid: str, family: str, identity: str) -> str:
    """One connection per agency, platform family and signed in identity: the
    same person signing in again replaces its sign in, another identity is
    another connection."""
    return hashlib.sha256(f"{oid}\n{family}\n{identity}".encode()).hexdigest()[:16]


def secret_name(family: str, cid: str) -> str:
    return f"conn-{family}-{cid}"


def digits(platform: str, account) -> str:
    k = cm.key(platform, account)
    return k.split(":", 1)[1] if k else ""


def account_doc_id(platform: str, account) -> str:
    d = digits(platform, account)
    return f"{platform}__{d}" if d else ""


def id_label(platform: str, account) -> str:
    """An account's number the way the platform writes it."""
    if platform == "gads":
        return landing.gads_fmt(account)
    if platform == "meta":
        return landing.meta_id(account)
    return re.sub(r"[^0-9]", "", str(account or ""))


def msads_sub(row: dict) -> list[str]:
    """How a Microsoft Ads account is named under its name: the Number
    Microsoft shows, the numeric account id every call uses, and the manager
    customer it is reached through (round 149)."""
    out = []
    if row.get("number"):
        out.append(f"Number {row['number']}")
    out.append(f"Account id {id_label('msads', row.get('id'))}")
    if row.get("login"):
        out.append(f"through manager customer {re.sub(r'[^0-9]', '', str(row['login']))}")
    return out


def today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def when(value):
    try:
        t = dt.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def due(conn: dict, now=None, hours: int = REFRESH_HOURS) -> bool:
    """Is this connection's account list due to be read again?"""
    now = now or dt.datetime.now(dt.timezone.utc)
    at = when(conn.get("refreshed_at"))
    return at is None or (now - at).total_seconds() >= hours * 3600


def age(value, now=None) -> str:
    """"11 hours ago", "3 days ago", "just now"; "never" when unknown."""
    at = when(value)
    if at is None:
        return "never"
    now = now or dt.datetime.now(dt.timezone.utc)
    s = max(0, int((now - at).total_seconds()))
    if s < 90:
        return "just now"
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if s >= size:
            n = s // size
            return f"{n} {word}{'s' if n != 1 else ''} ago"
    return "just now"


def day_label(iso) -> str:
    try:
        d = dt.date.fromisoformat(str(iso or "")[:10])
    except ValueError:
        return ""
    return f"{d:%b} {d.day:02d}, {d.year}"


# ------------------------------------------------------------------ the agency's clients

def client_index(clients) -> list[dict]:
    """[{slug, name, has: {platform: key}, reads: {platform: {key: [campaign
    ids]}}}] for every client of the agency, by name: what the Assign to list
    offers. `has` is each platform's main account; round 130's `reads` is
    every account the client reads there (its extra accounts too), with the
    campaigns it reads of each (empty: the whole account)."""
    try:
        from campaign_split import read_keys
    except ImportError:  # the repo layout
        from portal.campaign_split import read_keys
    out = []
    for c in clients or []:
        slug = str(c.get("slug") or "")
        if not slug:
            continue
        out.append({"slug": slug, "name": str(c.get("name") or slug), "has": cm._client_keys(c),  # noqa: SLF001
                    "reads": read_keys(c), "logo": bool(c.get("logo_v"))})
    out.sort(key=lambda x: (x["name"].casefold(), x["slug"]))
    return out


def readers_of(index) -> dict:
    """{account key: [client entries]}: who reads each account now, as a main
    account, an extra account or by some of its campaigns."""
    out: dict[str, list] = {}
    for c in index:
        keys = list(c["has"].values())
        for _plat, m in (c.get("reads") or {}).items():
            keys += [k for k in m if k not in keys]
        for k in keys:
            out.setdefault(k, []).append(c)
    return out


def campaigns_read(c: dict, platform: str, key: str) -> list:
    """The campaigns of one account a client entry reads ([]: all of it, or
    none of it)."""
    return list(((c.get("reads") or {}).get(platform) or {}).get(key) or [])


def auto_match(name: str, platform: str, index) -> tuple[str, str]:
    """The exact name rule. (slug, "") when exactly one client of the agency
    carries this account's name, capitals and spacing aside, and reads no
    account of this platform yet; ("", why) otherwise, where why is "" when
    no client has the name at all."""
    want = norm_name(name)
    if not want:
        return "", ""
    same = [c for c in index if norm_name(c["name"]) == want]
    if not same:
        return "", ""
    if len(same) > 1:
        return "", f"{len(same)} clients are named {name}, so it was not matched"
    c = same[0]
    if c["has"].get(platform):
        return "", f"{c['name']} already reads a {PLATFORMS[platform]['label']} {PLATFORMS[platform]['noun']}, " \
                   "so it was not matched"
    return c["slug"], ""


def client_sites(accounts: dict, index) -> dict:
    """{slug: set of websites} from the recorded accounts each client reads:
    what a suggestion is made from."""
    by_key = {str(a.get("key") or ""): a for a in accounts.values()}
    out: dict[str, set] = {}
    for c in index:
        for _plat, k in c["has"].items():
            for s in (by_key.get(k) or {}).get("sites") or []:
                out.setdefault(c["slug"], set()).add(s)
    return out


def suggestions(acct: dict, index, sites_of: dict, limit: int = 3) -> list[str]:
    """Clients that send people to this account's main website. A suggestion,
    never a match: Jefe's rule matches names only."""
    primary = ((acct.get("sites") or [""])[0]) or ""
    if not primary:
        return []
    return [c["slug"] for c in index if primary in sites_of.get(c["slug"], set())][:limit]


# ------------------------------------------------------------------ rows

def build_rows(platform: str, accounts: dict, index, connections: dict, now=None) -> list[dict]:
    """One row per recorded account of this platform, newest first: the
    account, its connection, when it was first seen, who reads it."""
    now = now or dt.datetime.now(dt.timezone.utc)
    readers = readers_of(index)
    sites_of = client_sites(accounts, index)
    rows = []
    for a in accounts.values():
        if a.get("platform") != platform:
            continue
        k = str(a.get("key") or "")
        who = readers.get(k, [])
        conn = connections.get(str(a.get("connection") or "")) or {}
        last = str(a.get("last_seen") or "")
        stale = False
        try:
            stale = (now.date() - dt.date.fromisoformat(last[:10])).days >= STALE_DAYS
        except ValueError:
            stale = False
        # Round 130: a client reading some campaigns of the account is a part
        # of a split, never a second whole reader.
        # Round 131: a stored scope that cannot be read is a part too (it
        # blocks), counted as no campaign and said as unreadable.
        split = [{"slug": c["slug"], "name": c["name"],
                  "n": len([i for i in campaigns_read(c, platform, k) if i != UNREADABLE_ID]),
                  "unreadable": UNREADABLE_ID in campaigns_read(c, platform, k)}
                 for c in who if campaigns_read(c, platform, k)]
        whole = [c for c in who if not campaigns_read(c, platform, k)]
        state = ("unassigned" if not who else "split" if split and not whole
                 else "assigned" if len(whole) == 1 and not split else "conflict")
        rows.append({
            "key": k, "digits": k.split(":", 1)[1] if ":" in k else "", "id": str(a.get("id") or ""),
            "name": str(a.get("name") or "") or landing.connection_label(platform, a.get("id")),
            "login": str(a.get("login") or ""), "status": str(a.get("status") or ""),
            "number": str(a.get("number") or ""),
            "connection": str(a.get("connection") or ""), "conn_label": str(conn.get("label") or ""),
            "conn_ok": conn.get("status", "ok") == "ok" if conn else False,
            "first_seen": str(a.get("first_seen") or ""), "last_seen": last, "stale": stale,
            "readers": who, "state": state, "split": split,
            "auto": a.get("auto") or {}, "sites": list(a.get("sites") or []),
            "suggest": [] if who else suggestions(a, index, sites_of)})
    rows.sort(key=lambda r: (r["first_seen"], r["name"].casefold()), reverse=True)
    return rows


def split_text(parts) -> str:
    """"Split: 3 campaigns to Acme, 2 to Beta" from [{name, n}]. Round 131:
    a part whose stored campaigns cannot be read is said so, never counted."""
    bits = []
    for i, s in enumerate(parts or []):
        if s.get("unreadable"):
            bits.append(f"stored campaigns of {s['name']} cannot be read")
            continue
        n = int(s.get("n") or 0)
        bits.append(f"{n} {'campaign' if n == 1 else 'campaigns'} to {s['name']}" if not bits
                    else f"{n} to {s['name']}")
    return "Split: " + ", ".join(bits) if bits else ""


def counts(rows) -> dict:
    return {"all": len(rows), "assigned": sum(1 for r in rows if r["state"] != "unassigned"),
            "unassigned": sum(1 for r in rows if r["state"] == "unassigned"),
            "stale": sum(1 for r in rows if r["stale"])}


def filter_rows(rows, q: str = "", show: str = "all") -> list[dict]:
    """Search matches the account's name, its number, its connection and the
    client that reads it; show narrows to assigned or unassigned."""
    q = norm_name(q)
    qd = re.sub(r"[^0-9]", "", q)
    out = []
    for r in rows:
        if show == "unassigned" and r["state"] != "unassigned":
            continue
        if show == "assigned" and r["state"] == "unassigned":
            continue
        if q:
            hay = norm_name(" ".join([r["name"], r["id"], r["conn_label"]] + [c["name"] for c in r["readers"]]))
            if q not in hay and not (qd and len(qd) >= 3 and qd in r["digits"]):
                continue
        out.append(r)
    return out


def paginate(rows, page, per) -> tuple[list, int, int]:
    try:
        per = int(per)
    except (TypeError, ValueError):
        per = DEFAULT_PER
    per = per if per in PER_PAGE else DEFAULT_PER
    pages = max(1, -(-len(rows) // per))
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = min(max(1, page), pages)
    return rows[(page - 1) * per: page * per], page, pages


# ------------------------------------------------------------------ the page

ICON_EDIT = ("<svg viewBox='0 0 20 20' width='15' height='15' aria-hidden='true'><path fill='currentColor' "
             "d='M13.6 2.9a2 2 0 0 1 2.8 0l.7.7a2 2 0 0 1 0 2.8L7.3 16.2 3 17l.8-4.3z'/></svg>")
ICON_UNASSIGN = ("<svg viewBox='0 0 20 20' width='16' height='16' aria-hidden='true'><circle cx='8' cy='6' r='3.2' "
                 "fill='currentColor'/><path fill='currentColor' d='M2 16.5c0-3.2 2.7-5.3 6-5.3 1.2 0 2.3.3 3.2.8'/>"
                 "<path d='M13 12.5l4.5 4.5M17.5 12.5L13 17' stroke='currentColor' stroke-width='1.8' "
                 "stroke-linecap='round'/></svg>")
ICON_DOWN = "<svg viewBox='0 0 20 20' width='12' height='12' aria-hidden='true'><path fill='currentColor' d='M5 7l5 6 5-6z'/></svg>"
ICON_OK = ("<svg viewBox='0 0 20 20' width='16' height='16' aria-hidden='true'><circle cx='10' cy='10' r='9' "
           "fill='currentColor'/><path d='M6 10.3l2.6 2.6L14.2 7' stroke='#fff' stroke-width='2' fill='none' "
           "stroke-linecap='round' stroke-linejoin='round'/></svg>")


def _q(esc, **params) -> str:
    from urllib.parse import urlencode
    return esc("?" + urlencode({k: v for k, v in params.items() if v not in (None, "")}), quote=True)


def header(esc, *, oid: str, platform: str, tab: str, updated: str, token: str, can: bool, back: str,
           logos=None, now=None) -> str:
    p = PLATFORMS[platform]
    fam = p["family"]
    tile = landing._tile(esc, platform, p["letters"], p["color"], logos)  # noqa: SLF001
    fetch = (f"<form method='post' action='/org/{esc(oid, quote=True)}/data/{platform}/fetch' class='as-fetch-form' "
             f"data-turbo='false'><input type='hidden' name='t' value='{esc(token, quote=True)}'>"
             f"<button class='as-fetch' type='submit'>Fetch {esc(p['nouns'])} now</button></form>") if can else ""
    tabs = "".join(
        f"<a href='/org/{esc(oid, quote=True)}/data/{platform}{_q(esc, tab=k)}'"
        + (" aria-current='page' class='on'" if k == tab else "") + f">{esc(label)}</a>"
        for k, label in TABS)
    siblings = "".join(
        f"<a href='/org/{esc(oid, quote=True)}/data/{k}{_q(esc, tab=tab)}'" + (" class='on'" if k == platform else "")
        + f">{esc(PLATFORMS[k]['label'])}</a>" for k in PLATFORMS)
    return (f"<div class='as-top'><a class='as-back' href='{esc(back, quote=True)}' aria-label='Back to connections'>"
            "&larr;</a><div class='as-titlebox'>" + tile + f"<h1>{esc(p['label'])}</h1></div>"
            f"<div class='as-upd'><span>{esc(FAMILY_LABEL[fam])} {esc(p['nouns'])} last read "
            f"<b>{esc(age(updated, now))}</b></span>{fetch}</div></div>"
            f"<nav class='as-platforms' aria-label='Platforms'>{siblings}</nav>"
            f"<nav class='as-tabs' aria-label='{esc(p['label'])} pages'>{tabs}</nav>")


def notice(esc, msg: str, tone: str = "info") -> str:
    if not msg:
        return ""
    return f"<p class='as-note{' as-note-bad' if tone == 'bad' else ''}' role='status'>{esc(msg)}</p>"


def _client_pill(esc, oid: str, platform: str, row: dict, c: dict, token: str, can: bool) -> str:
    logo = (f"<img src='/c/{esc(c['slug'], quote=True)}/logo' alt='' class='as-logo'>" if c.get("logo") else "")
    if not can:
        return f"<span class='as-pill'>{logo}<span>{esc(c['name'])}</span></span>"
    base = f"/org/{esc(oid, quote=True)}/data/{platform}"
    edit = (f"<a class='as-edit' href='{base}/assign{_q(esc, acct=row['digits'], **{'from': c['slug']})}' data-pick "
            f"data-acct='{esc(row['digits'], quote=True)}' data-name='{esc(row['name'], quote=True)}' "
            f"data-from='{esc(c['slug'], quote=True)}' aria-label='Change the client for {esc(row['name'], quote=True)}'>"
            f"{ICON_EDIT}</a>")
    un = (f"<form method='post' action='{base}/unassign' class='as-un' data-turbo='false' "
          f"data-confirm='Unassign {esc(row['name'], quote=True)} from {esc(c['name'], quote=True)}? Its reads stop; "
          "the data already read stays with the client.'>"
          f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
          f"<input type='hidden' name='acct' value='{esc(row['digits'], quote=True)}'>"
          f"<input type='hidden' name='from' value='{esc(c['slug'], quote=True)}'>"
          f"<button type='submit' class='as-unbtn' aria-label='Unassign {esc(row['name'], quote=True)} from "
          f"{esc(c['name'], quote=True)}'>{ICON_UNASSIGN}</button></form>")
    return (f"<span class='as-assigned'><span class='as-pill'>{logo}<span title='{esc(c['name'], quote=True)}'>"
            f"{esc(c['name'])}</span>{edit}</span>{un}</span>")


def table_row(esc, *, oid: str, platform: str, row: dict, token: str, can: bool, names: dict) -> str:
    p = PLATFORMS[platform]
    sub = [id_label(platform, row["id"])]
    if platform == "msads":
        sub = msads_sub(row)
    elif row["login"]:
        sub.append(f"through manager {landing.gads_fmt(row['login'])}")
    if platform == "meta" and row["status"] == "inactive":
        sub.append("inactive on Meta")
    stale = (f"<small class='as-stale'>Not listed by its connection since {esc(day_label(row['last_seen']))}</small>"
             if row["stale"] else "")
    conn = (f"<span class='as-conn'><span class='as-okicon'>{ICON_OK}</span><span class='as-conn-l' "
            f"title='{esc(row['conn_label'], quote=True)}'>{esc(row['conn_label'])}</span></span>"
            if row["conn_ok"] else
            f"<span class='as-conn as-conn-off'>{esc(row['conn_label'] or 'No connection')}"
            "<small>Sign in again on Manage connections</small></span>")
    connect = ""
    if can and platform in LEDGER:
        # Round 130: connect the account by campaign, beside Assign to.
        connect = (f"<a class='as-camps' href='/org/{esc(oid, quote=True)}/data/{platform}/campaigns"
                   f"{_q(esc, acct=row['digits'])}' aria-label='Connect campaigns of {esc(row['name'], quote=True)}'>"
                   "Connect campaigns</a>")
    if row["state"] == "split":
        status = "<span class='as-st as-st-on'>Split</span>"
        parts = sorted(row.get("split") or [], key=lambda s: (-s["n"], s["name"].casefold()))
        who = f"<span class='as-split'>{esc(split_text(parts))}</span>" + connect
    elif row["state"] == "assigned":
        status = "<span class='as-st as-st-on'>Assigned</span>"
        who = _client_pill(esc, oid, platform, row, row["readers"][0], token, can)
    elif row["state"] == "conflict":
        status = "<span class='as-st as-st-warn'>Two clients</span>"
        who = "".join(_client_pill(esc, oid, platform, row, c, token, can) for c in row["readers"]) + \
            "<small class='as-why'>More than one client reads it. Unassign the one it does not belong to.</small>"
    else:
        status = "<span class='as-st'>Unassigned</span>"
        hint = ""
        if row["suggest"]:
            hint = ("<small class='as-hint'>Same website as " + ", ".join(esc(names.get(s, s)) for s in row["suggest"])
                    + "</small>")
        elif row["auto"].get("why"):
            hint = f"<small class='as-hint'>{esc(row['auto']['why'])}.</small>"
        who = ((f"<a class='as-assign' href='/org/{esc(oid, quote=True)}/data/{platform}/assign"
                f"{_q(esc, acct=row['digits'])}' data-pick data-acct='{esc(row['digits'], quote=True)}' "
                f"data-name='{esc(row['name'], quote=True)}' data-suggest='{esc(','.join(row['suggest']), quote=True)}'>"
                f"<span>Assign to</span>{ICON_DOWN}</a>" + connect) if can
               else "<span class='as-muted'>Not assigned</span>") + hint
    check = (f"<input type='checkbox' name='acct' value='{esc(row['digits'], quote=True)}' form='as-bulk' "
             f"data-row-check aria-label='Select {esc(row['name'], quote=True)}'>") if can else ""
    return (f"<tr data-acct='{esc(row['digits'], quote=True)}' data-state='{row['state']}'>"
            f"<td class='as-c'>{check}</td>"
            f"<td class='as-tdname'><span class='as-name'>{esc(row['name'])}</span><small>{esc(' · '.join(sub))}</small>"
            f"{stale}</td>"
            f"<td class='as-tdconn'>{conn}</td><td class='as-when'>{esc(day_label(row['first_seen']))}</td>"
            f"<td class='as-tdst'>{status}</td><td class='as-who'>{who}</td></tr>")


def assignments_tab(esc, *, oid: str, platform: str, rows: list, index: list, token: str, can: bool, q: str,
                    show: str, page, per, can_users: bool) -> str:
    p = PLATFORMS[platform]
    n = counts(rows)
    shown = filter_rows(rows, q, show)
    part, page, pages = paginate(shown, page, per)
    per_n = per if str(per).isdigit() and int(per) in PER_PAGE else DEFAULT_PER
    names = {c["slug"]: c["name"] for c in index}
    base = f"/org/{esc(oid, quote=True)}/data/{platform}"
    chips = "".join(
        f"<a class='as-chip{' on' if show == k else ''}' href='{base}{_q(esc, tab='assignments', show=k, q=q, per=per_n)}'>"
        f"{esc(label)} ({n[k]})</a>" for k, label in SHOWS)
    chips += ("<button type='button' class='as-chip' data-show-selected aria-pressed='false'>"
              "Selected (<span data-selected-count>0</span>)</button>") if can else ""
    per_opts = "".join(f"<option value='{v}'{' selected' if v == per_n else ''}>{v} per page</option>"
                       for v in PER_PAGE)
    find = (f"<form class='as-find' method='get' action='{base}' role='search'>"
            "<input type='hidden' name='tab' value='assignments'>"
            f"<input type='hidden' name='show' value='{esc(show, quote=True)}'>"
            f"<label class='as-search'><span class='as-hide'>Search</span><input type='search' name='q' "
            f"value='{esc(q, quote=True)}' placeholder='Search {n['all']} {esc(p['nouns'])}' autocomplete='off'></label>"
            f"<label class='as-per'><span class='as-hide'>Rows per page</span><select name='per' "
            f"data-autosubmit>{per_opts}</select></label><button class='as-hide-js' type='submit'>Search</button></form>")
    bulk = ""
    if can:
        bulk = (f"<form id='as-bulk' class='as-bulk' method='post' action='{base}/bulk' data-turbo='false' data-bulk>"
                f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                "<span class='as-bulk-n'><b data-selected-count>0</b> selected</span>"
                "<button type='submit' name='op' value='create' class='as-btn'>Make a client for each</button>"
                "<button type='submit' name='op' value='unassign' class='as-btn as-btn-quiet' "
                "data-confirm='Unassign every selected account? Their reads stop; data already read stays.'>"
                "Unassign</button>"
                "<small>Make a client for each: an account joins the client with exactly its name, or becomes a "
                "new client named after it.</small></form>")
    if not rows:
        body = (f"<div class='as-empty'><p>No {esc(p['nouns'])} recorded yet.</p><p>Sign in to "
                f"{esc(FAMILY_LABEL[p['family']])} on <a href='{base}{_q(esc, tab='connections')}'>Manage "
                f"connections</a>: every {esc(p['noun'])} it can read is listed here.</p></div>")
    elif not part:
        body = "<div class='as-empty'><p>Nothing matches this search.</p></div>"
    else:
        head = ("<thead><tr><th class='as-c'>"
                + ("<input type='checkbox' data-all aria-label='Select every account on this page'>" if can else "")
                + "</th><th scope='col'>Account name</th><th scope='col'>Connection</th>"
                "<th scope='col' aria-sort='descending'>Date first seen</th><th scope='col'>Assignment status</th>"
                "<th scope='col'>Assigned client</th></tr></thead>")
        body = (f"<div class='as-scroll'><table class='as-table'>{head}<tbody>"
                + "".join(table_row(esc, oid=oid, platform=platform, row=r, token=token, can=can, names=names)
                          for r in part) + "</tbody></table></div>")
    pager = ""
    if pages > 1:
        links = []
        for i in range(1, pages + 1):
            if i in (1, pages) or abs(i - page) <= 2:
                links.append(f"<a href='{base}{_q(esc, tab='assignments', show=show, q=q, per=per_n, page=i)}'"
                             + (" aria-current='page' class='on'" if i == page else "") + f">{i}</a>")
            elif links and links[-1] != "<span>&hellip;</span>":
                links.append("<span>&hellip;</span>")
        pager = f"<nav class='as-pages' aria-label='Pages'>{''.join(links)}</nav>"
    # Round 130: a client that reads a Google Ads or Meta account already can
    # take another (`reads`: offered with a note); only a Google Analytics 4
    # property stays one per client (`has`: out of reach).
    data = json.dumps({"clients": [{"slug": c["slug"], "name": c["name"],
                                    "has": sorted(p_ for p_ in c["has"] if p_ not in LEDGER),
                                    "reads": sorted(p_ for p_ in c["has"] if p_ in LEDGER)} for c in index],
                       "platform": platform, "label": p["label"], "noun": p["noun"]}).replace("</", "<\\/")
    return (f"<div class='as-lead'><h2>Assign a {esc(p['label'])} {esc(p['noun'])} to its client</h2>"
            f"<p>{esc(p['article'].capitalize())} {esc(p['noun'])} named exactly like a client joins it when it is first "
            "seen. Assign the rest here: "
            "pick a client, or make a new one.</p></div>"
            f"<div class='as-bar'>{find}<div class='as-chips'>{chips}</div></div>{bulk}{body}{pager}"
            + (f"<script type='application/json' id='as-data'>{data}</script>"
               + pick_forms(esc, oid=oid, platform=platform, token=token, can_users=can_users) if can else ""))


def pick_forms(esc, *, oid: str, platform: str, token: str, can_users: bool) -> str:
    """The one form a choice in the Assign to list submits, and the New
    client popup."""
    base = f"/org/{esc(oid, quote=True)}/data/{platform}"
    return (f"<form id='as-do' method='post' action='{base}/assign' data-turbo='false' hidden>"
            f"<input type='hidden' name='t' value='{esc(token, quote=True)}'><input type='hidden' name='acct'>"
            "<input type='hidden' name='to'><input type='hidden' name='from'></form>"
            "<dialog id='as-new' class='as-modal' aria-labelledby='as-new-h'>"
            + new_client_form(esc, action=f"{base}/assign", token=token, acct="", name="", frm="",
                              can_users=can_users, dialog=True)
            + "</dialog>")


def _vfield(id_: str) -> str:
    """Round 393: the optional business vertical (portal/verticals.py)."""
    try:
        import verticals as _v
    except ImportError:  # pragma: no cover - repo layout
        from portal import verticals as _v
    return _v.field_html(id_) + _mfield(id_ + "-m")


def _mfield(id_: str) -> str:
    """Round 410 (section 8 round 1): the optional measurement mode, Revenue or Leads."""
    try:
        import measurement_mode as _m
    except ImportError:  # pragma: no cover - repo layout
        from portal import measurement_mode as _m
    return _m.field_html(id_)


def new_client_form(esc, *, action: str, token: str, acct: str, name: str, frm: str, can_users: bool,
                    dialog: bool = False) -> str:
    user = ""
    if can_users:
        user = ("<div class='as-user'><label class='as-toggle'><input type='checkbox' name='make_user' value='1' "
                "data-user-toggle><span>Create a client user</span></label>"
                "<p class='as-small'>So the client can sign in and open their own dashboards.</p>"
                "<div class='as-user-fields' data-user-fields><label>Their email<input type='email' name='user_email' "
                "autocomplete='off'></label><label>Access<select name='user_role'>"
                "<option value='viewer' selected>Read only</option><option value='analyst'>Analyst</option>"
                "<option value='manager'>Manager</option></select></label></div></div>")
    close = ("<button type='button' class='as-x' data-close aria-label='Close'>&times;</button>" if dialog else "")
    return (f"<form method='post' action='{esc(action, quote=True)}' enctype='multipart/form-data' data-turbo='false' "
            "class='as-newform'>" + close
            + f"<h2 id='as-new-h'>New client</h2>"
            f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
            f"<input type='hidden' name='acct' value='{esc(acct, quote=True)}' data-new-acct>"
            "<input type='hidden' name='to' value='new'>"
            f"<input type='hidden' name='from' value='{esc(frm, quote=True)}' data-new-from>"
            "<div class='as-newgrid'><div>"
            f"<label>Company name<input type='text' name='name' value='{esc(name, quote=True)}' maxlength='60' required "
            "data-new-name placeholder='Type a name'></label>"
            "<label>Website<input type='text' name='website' placeholder='acme.com' maxlength='200' "
            "autocomplete='off'></label>" + _vfield("as-new-vert" + ("-d" if dialog else "")) + "</div>"
            "<label class='as-drop'><input type='file' name='logo' accept='image/png,image/jpeg,image/webp' "
            "data-logo-input><span>Upload a logo</span><small data-logo-name>PNG, JPEG or WebP</small></label></div>"
            + user
            + "<div class='as-acts'>" + ("<button type='button' class='as-btn as-btn-quiet' data-close>Cancel</button>"
                                         if dialog else "")
            + "<button type='submit' class='as-btn as-btn-go'>Create and assign</button></div></form>")


def assign_page(esc, *, oid: str, platform: str, row: dict, index: list, token: str, frm: str,
                can_users: bool) -> str:
    """The Assign to list without the page's script: every client, and the
    New client form. The table's link lands here when scripts do not run."""
    p = PLATFORMS[platform]
    base = f"/org/{esc(oid, quote=True)}/data/{platform}"
    def busy(c):
        return bool(c["has"].get(platform)) and c["slug"] != frm and platform not in LEDGER

    def more(c):
        return bool(c["has"].get(platform)) and c["slug"] != frm and platform in LEDGER
    opts = "".join(
        f"<option value='c:{esc(c['slug'], quote=True)}'{' disabled' if busy(c) else ''}>"
        f"{esc(c['name'])}{' (reads one already)' if busy(c) else ' (adds another account)' if more(c) else ''}"
        "</option>" for c in index)
    return (f"<p><a class='backlink' href='{base}{_q(esc, tab='assignments')}'>&larr; {esc(p['label'])} assignments</a></p>"
            f"<h1>{esc(row['name'])}</h1><p class='as-muted'>{esc(landing.connection_label(platform, row['id']))}</p>"
            f"<form method='post' action='{base}/assign' data-turbo='false' class='as-card'>"
            f"<h2>Assign to a client</h2><input type='hidden' name='t' value='{esc(token, quote=True)}'>"
            f"<input type='hidden' name='acct' value='{esc(row['digits'], quote=True)}'>"
            f"<input type='hidden' name='from' value='{esc(frm, quote=True)}'>"
            f"<label>Client<select name='to' required><option value=''>Choose a client</option>{opts}</select></label>"
            "<div class='as-acts'><button type='submit' class='as-btn as-btn-go'>Assign</button></div></form>"
            "<div class='as-card'>"
            + new_client_form(esc, action=f"{base}/assign", token=token, acct=row["digits"], name=row["name"], frm=frm,
                              can_users=can_users)
            + "</div>")


def overview_tab(esc, *, oid: str, platform: str, rows: list, connections: list, updated: str, now=None) -> str:
    p = PLATFORMS[platform]
    n = counts(rows)
    base = f"/org/{esc(oid, quote=True)}/data/{platform}"
    tiles = "".join(
        f"<a class='as-tile-n' href='{base}{_q(esc, tab='assignments', show=show)}'><b>{v}</b><span>{esc(label)}</span></a>"
        for v, label, show in ((n["all"], f"{p['nouns'].capitalize()} found", "all"),
                               (n["assigned"], "Assigned", "assigned"),
                               (n["unassigned"], "Unassigned", "unassigned")))
    stale = (f"<p class='as-note'>{n['stale']} {esc(p['noun'] if n['stale'] == 1 else p['nouns'])} "
             f"{'has' if n['stale'] == 1 else 'have'} not been listed by {'its' if n['stale'] == 1 else 'their'} "
             f"connection for {STALE_DAYS} days or more; the sign in may have lost access. They stay assigned "
             "until you unassign them.</p>") if n["stale"] else ""
    return (f"<div class='as-tiles'>{tiles}</div>{stale}"
            "<div class='as-card'><h2>How accounts are matched</h2>"
            f"<p>When {esc(p['article'])} {esc(p['noun'])} is first seen, it joins the client whose name is exactly its "
            "name, capitals and spacing aside. Nothing else is matched automatically: a similar name is not the "
            "name, and a client that sends people to the same website is only offered as a suggestion. Until a "
            "card is on file nothing is assigned, and exact names wait for the first read after one is added.</p>"
            "<p>A choice you make on Assignments is kept. The next read never undoes it, and an account you "
            "unassign is never matched again by itself.</p>"
            f"<p>{esc(FAMILY_LABEL[p['family']])} is read again every day, and when you press Fetch "
            f"{esc(p['nouns'])} now, so "
            f"{esc(p['article'])} {esc(p['noun'])} created later shows up here unassigned, with the day it was first "
            f"seen. Last read {esc(age(updated, now))}; {len(connections)} "
            f"connection{'s' if len(connections) != 1 else ''}.</p></div>")


def connections_tab(esc, *, oid: str, platform: str, connections: list, users: dict, token: str, can: bool,
                    now=None) -> str:
    p = PLATFORMS[platform]
    fam = p["family"]
    rows = ""
    for c in connections:
        cid = str(c.get("cid") or "")
        found = ", ".join(f"{int((c.get('counts') or {}).get(k) or 0)} {PLATFORMS[k]['nouns'] if int((c.get('counts') or {}).get(k) or 0) != 1 else PLATFORMS[k]['noun']}"
                          for k in FAMILY_PLATFORMS[fam])
        state = ("<span class='as-st as-st-on'>Connected</span>" if c.get("status", "ok") == "ok" else
                 "<span class='as-st as-st-warn'>Being removed</span>" if c.get("status") == "retiring" else
                 "<span class='as-st as-st-warn'>Sign in again</span>")
        err = f"<small class='as-why'>{esc(str(c.get('refresh_error') or ''))}</small>" if c.get("refresh_error") else ""
        n_users = len(users.get(cid, []))
        acts = ""
        again = fam + ("/google" if fam == "msads" and c.get("identity_provider") == "google" else "")
        if can:
            acts = (f"<form method='post' action='/org/{esc(oid, quote=True)}/connect/{again}' data-turbo='false'>"
                    f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                    "<button type='submit' class='as-btn as-btn-quiet'>Sign in again</button></form>"
                    f"<form method='post' action='/org/{esc(oid, quote=True)}/data/connections/{esc(cid, quote=True)}"
                    f"/remove' data-turbo='false' data-confirm='Remove this connection? Nothing is read through it "
                    "after this.'>"
                    f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                    f"<input type='hidden' name='back' value='{esc(platform, quote=True)}'>"
                    "<button type='submit' class='as-btn as-btn-quiet'"
                    + (" disabled title='Clients read through it'" if n_users else "") + ">Remove</button></form>")
        via = (" with Google" if c.get("identity_provider") == "google" else " with Microsoft") if fam == "msads" else ""
        rows += (f"<tr><td><span class='as-name'>{esc(str(c.get('label') or ''))}</span>"
                 f"<small>Signed in{via} by {esc(str(c.get('by') or ''))} on {esc(day_label(c.get('at')))}</small></td>"
                 f"<td>{state}{err}</td><td>{esc(found)}</td><td>{esc(age(c.get('refreshed_at'), now))}</td>"
                 f"<td>{n_users}</td><td class='as-acts-cell'>{acts}</td></tr>")
    add = (f"<form method='post' action='/org/{esc(oid, quote=True)}/connect/{fam}' data-turbo='false' class='as-add'>"
           f"<input type='hidden' name='t' value='{esc(token, quote=True)}'><button type='submit' class='as-btn as-btn-go'>"
           f"Add a {esc(FAMILY_LABEL[fam])} sign in</button></form>") if can else ""
    if can and fam == "msads":
        # Round 149: Microsoft Ads accepts a Google account's sign in too, for
        # people whose Microsoft Ads login is a Google identity.
        add += (f"<form method='post' action='/org/{esc(oid, quote=True)}/connect/msads/google' data-turbo='false' "
                f"class='as-add'><input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                "<button type='submit' class='as-btn as-btn-quiet'>Add a Microsoft Ads sign in with Google</button>"
                "</form>")
    table = (("<div class='as-scroll'><table class='as-table'><thead><tr><th scope='col'>Connection</th>"
              "<th scope='col'>State</th><th scope='col'>Found</th><th scope='col'>Last read</th>"
              "<th scope='col'>Clients read through it</th><th scope='col'></th></tr></thead><tbody>"
              + rows + "</tbody></table></div>") if rows else
             f"<div class='as-empty'><p>No {esc(FAMILY_LABEL[fam])} sign in yet.</p></div>")
    # Round 130 (Codex R129-C04): a client still reading through a connection
    # that is no longer here is said, never hidden. Signing in again with that
    # account brings the connection back and moves the client onto it.
    shown = {str(c.get("cid") or "") for c in connections}
    lost = sorted({n for cid, names in users.items() if cid not in shown for n in names})
    orphan = (f"<p class='as-note as-note-bad'>{esc(', '.join(lost[:6]))}{' and more' if len(lost) > 6 else ''} "
              f"still read through a {esc(FAMILY_LABEL[fam])} connection that is no longer listed here. Sign in again "
              "with that account to list it and move them onto it, or assign them again.</p>") if lost else ""
    return (f"<div class='as-lead'><h2>{esc(FAMILY_LABEL[fam])} connections</h2><p>Each connection is one sign in. "
            f"Every {esc(p['noun'])} it can read is listed on Assignments. A person who can reach other accounts "
            "adds their own sign in here.</p></div>" + orphan + add + table)
