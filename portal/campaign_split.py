"""Several accounts per client, and connecting an account by campaign
(round 130).

Jefe, Sep 26 2026: "one client, several accounts", and, because Meta and
TikTok cap how many ad accounts an agency may make, so agencies run several
clients inside one ad account: "the priority should be account but we can do
campaign ... i want to make sure where its a connection it has an option of
connect account or connect campaign".

The rules this module keeps (app.py does the reads, the leases and the
writes; src/accounts.py is the pipeline's side of the same record):

  * A client holds several accounts of a platform. Its main account stays in
    the platform block's own fields (the primary); the others are listed in
    the block's `accounts`. Assigning an account to a client that already
    reads one adds it; unassigning takes off just that one; when the primary
    goes, the next account takes its place.
  * An account can be connected by campaign instead: some of its campaigns to
    one client, others to another. The campaign sets of one account never
    overlap. An account assigned whole to a client is never also split, and a
    split account is never assigned whole until its campaigns are released.
  * A split account stays inside one agency: the account ledger holds it for
    the agency (tenancy.SPLIT), so one account, one workspace still holds,
    and it counts once on the bill however many clients read part of it.
  * A client that reads part of an account, or an account beside its main
    one, gets no live write surface on it (src/accounts.write_refusal).
  * Round 131: a stored campaign scope that cannot be read (Codex's round
    130 review: "123", a dict, a number, False, "", [""]) is never the whole
    account and never free. reads() marks it unreadable and keeps it as a
    part that blocks; holders() lists it under an UNREADABLE key, so the
    agency's hold on a split account is not released while such a client
    reads it, and the account is neither assigned whole nor split elsewhere
    until that record is fixed. reads(), holders() and refs() never raise on
    a malformed record: one bad record must not break the Assignments pages
    for everyone. place() refuses to write over an `accounts` value that
    cannot be read, so what the record says is never erased.

No Flask here.
"""
from __future__ import annotations

import copy

try:
    import assignments as _assign
    import connection_match as cm
    import connections_landing as landing
except ImportError:  # the repo layout
    from portal import assignments as _assign
    from portal import connection_match as cm
    from portal import connections_landing as landing

from src import accounts as acc

FIELD = {"gads": "customer_id", "meta": "ad_account_id", "msads": "account_id"}  # round 149: Microsoft Ads
# Round 149: what says how a Microsoft Ads account is read and what it is,
# taken whole from the next account when the main one goes.
MSADS_FIELDS = ("customer_id", "manager_customer_id", "identity_provider", "account_number", "name", "currency",
                "time_zone")
PLATFORMS = tuple(FIELD)
NEVER_CONNECTED = "never_connected"
MAX_CAMPAIGNS = 500     # the most campaigns the picker lists
MAX_PICK = 200          # the most campaigns one submit changes
UNREADABLE = acc.INVALID + ":"  # holders(): the key prefix of a client whose stored campaigns cannot be read


def _scope(value) -> tuple[list, bool]:
    """(campaigns, unreadable) of a stored scope, parsed strictly. An
    unreadable scope is kept as a part holding the poison marker, so every
    caller that asks "part or whole" hears part, never whole."""
    try:
        return acc.campaign_scope(value), False
    except acc.ScopeError:
        return list(acc.POISON), True


def unreadable(parts: dict) -> list:
    """[(slug, client name)] of the clients holders() found whose stored
    campaigns of the account cannot be read."""
    return [(v[0], v[1]) for k, v in (parts or {}).items() if str(k).startswith(UNREADABLE)]


def campaign_parts(parts: dict) -> dict:
    """holders()'s parts without the unreadable entries: campaign id to its
    holder."""
    return {k: v for k, v in (parts or {}).items() if not str(k).startswith(UNREADABLE)}


def unreadable_text(names) -> str:
    """The refusal a blocked account gives while a client's stored campaigns
    of it cannot be read."""
    who = ", ".join(n for n in names if n) or "a client"
    return (f"the stored campaigns of {who} on it cannot be read from the record, so nothing is connected or "
            "assigned until that record is fixed (unassigning the account from that client fixes it)")


# ------------------------------------------------------------------ the record

def reads(doc: dict) -> dict:
    """{platform: [{key, id, role, campaigns, names, secret_ref,
    unreadable}]} for every account a raw client record reads on Google Ads
    and Meta, primary first. `campaigns` empty means the whole account.
    Round 131: parsed strictly and never raising; a stored scope that cannot
    be read is `unreadable`, with `campaigns` holding the poison marker (a
    part, never the whole account)."""
    out = {}
    for plat, field in FIELD.items():
        block = (doc or {}).get(plat) or {}
        if not isinstance(block, dict):
            continue
        items = []
        primary = landing._live(block, field)  # noqa: SLF001
        k = cm.key(plat, primary)
        if k:
            camps, bad = _scope(block.get("campaign_ids"))
            items.append({"key": k, "id": primary, "role": "primary", "campaigns": camps,
                          "names": acc.campaign_names(block.get("campaign_names")),
                          "secret_ref": str(block.get("secret_ref") or ""), "unreadable": bad})
        for x in acc.entries(block):
            if not isinstance(x, dict):
                continue
            kx = cm.key(plat, x.get(field))
            if kx and all(i["key"] != kx for i in items):
                camps, bad = _scope(x.get("campaign_ids"))
                items.append({"key": kx, "id": str(x.get(field) or ""), "role": "extra", "campaigns": camps,
                              "names": acc.campaign_names(x.get("campaign_names")),
                              "secret_ref": str(x.get("secret_ref") or ""), "unreadable": bad})
        if items:
            out[plat] = items
    return out


def read_keys(doc: dict) -> dict:
    """{platform: {account key: [campaign ids]}}: what the Assignments table
    joins on (assignments.client_index)."""
    return {plat: {i["key"]: list(i["campaigns"]) for i in items} for plat, items in reads(doc).items()}


def refs(doc: dict, platforms) -> list[str]:
    """Every credential version a client record reads through on these
    platforms, its extra accounts included: who reads through a connection."""
    out = []
    for plat in platforms:
        block = (doc or {}).get(plat) or {}
        ref = str(block.get("secret_ref") or "") if isinstance(block, dict) else ""
        if ref:
            out.append(ref)
        for x in acc.entries(block):
            r = str((x or {}).get("secret_ref") or "") if isinstance(x, dict) else ""
            if r:
                out.append(r)
    return out


def place(block: dict, platform: str, entry: dict, campaigns=None, names=None) -> dict:
    """The platform block with this account added: as the primary when the
    client reads none, as its primary's campaign set when it is the primary,
    else in `accounts`. `campaigns` None or empty is the whole account."""
    field = FIELD[platform]
    b = copy.deepcopy(dict(block or {}))
    if not acc.accounts_ok(b):
        # Round 131: a malformed `accounts` value is never written over (that
        # would erase what the record says); the pipeline refuses it until
        # it is fixed.
        raise ValueError("the other accounts on this client's record cannot be read, so nothing is added to it "
                         "until that record is fixed")
    k = cm.key(platform, entry.get(field))
    camps = acc.campaign_list(campaigns)
    labels = {c: str((names or {}).get(c) or "")[:200] for c in camps}
    live = landing._live(b, field)  # noqa: SLF001
    extras = [x for x in acc.entries(b) if isinstance(x, dict)]
    if not live:
        b.update(entry)
        b.update({"enabled": True, "status": "ok"})
        b.pop("campaign_ids", None)
        b.pop("campaign_names", None)
        if camps:
            b["campaign_ids"], b["campaign_names"] = camps, labels
        if "accounts" in b:
            b["accounts"] = [x for x in extras if cm.key(platform, x.get(field)) != k]
        return b
    if cm.key(platform, live) == k:
        if camps:
            b["campaign_ids"], b["campaign_names"] = camps, labels
        else:
            b.pop("campaign_ids", None)
            b.pop("campaign_names", None)
        return b
    item = {**entry, "campaign_ids": camps, "campaign_names": labels}
    for i, x in enumerate(extras):
        if cm.key(platform, x.get(field)) == k:
            extras[i] = {**x, **item}
            break
    else:
        extras.append(item)
    b["accounts"] = extras
    return b


def remove(block: dict, platform: str, key: str, *, drop=None, by: str = "", at: str = "") -> tuple[dict, dict | None]:
    """(block, the account taken off or None when the block does not read
    it). With `drop`, only those campaigns go, and the account goes when
    none of its campaigns is left. When the primary goes, the first extra
    account takes its place; with none, the block is cleared exactly as
    round 129 cleared it."""
    field = FIELD[platform]
    b = copy.deepcopy(dict(block or {}))
    extras = [x for x in acc.entries(b) if isinstance(x, dict)]
    live = landing._live(b, field)  # noqa: SLF001
    gone = set(acc.campaign_list(drop)) if drop is not None else None
    if live and cm.key(platform, live) == key:
        had = acc.campaign_list(b.get("campaign_ids"))
        taken = {"key": key, "id": live, "role": "primary", "campaigns": had,
                 "secret_ref": str(b.get("secret_ref") or ""),
                 "unreadable": not acc.scope_readable(b.get("campaign_ids"))}
        if gone is not None and taken["unreadable"]:
            raise ValueError("its stored campaigns of that account cannot be read from the record, so none can be "
                             "released one by one; unassign the account from it instead")
        if gone is not None:
            left = [c for c in had if c not in gone]
            if left:
                b["campaign_ids"] = left
                b["campaign_names"] = {c: v for c, v in acc.campaign_names(b.get("campaign_names")).items()
                                       if c in left}
                return b, dict(taken, campaigns=[c for c in had if c in gone], partial=True)
        # Round 131: the next account is the first extra with a valid account
        # key, and every field that says how it is read (its id, credential,
        # mode and, on Google Ads, manager) is taken from it whole, empty when
        # it has none. Round 130 promoted the first entry even without an id
        # and copied only the fields present, so a removed primary could stay
        # the primary, or the promoted account read through the old primary's
        # credential or mode. An entry with no valid key cannot be read and is
        # never promoted; it is kept in `accounts` as it was, not dropped, so
        # nothing stored disappears without a person seeing it.
        at_i = next((i for i, x in enumerate(extras) if cm.key(platform, x.get(field))), None)
        if at_i is not None:
            nxt = extras.pop(at_i)
            for f in (field, "secret_ref", "mode", "connected_email", "connected_at", "note"):
                b[f] = str(nxt.get(f) or "")
            if platform == "gads":
                b["client_login_customer_id"] = acc.digits(nxt.get("client_login_customer_id"))
            if platform == "msads":
                for f in MSADS_FIELDS:
                    b[f] = acc.digits(nxt.get(f)) if f in ("customer_id", "manager_customer_id") else \
                        str(nxt.get(f) or "")
                # Review TR-152B-5: the promoted account brings its own sign in
                # state (round 152b marks an extra on its entry); the old main
                # account's state goes with it, never onto the new main.
                for f in ("auth_failed_at", "auth_note", "auth_failed_since"):
                    b[f] = str(nxt.get(f) or "")
            b.pop("expires_at", None)
            if nxt.get("expires_at"):
                b["expires_at"] = nxt["expires_at"]
            b.pop("campaign_ids", None)
            b.pop("campaign_names", None)
            raw = nxt.get("campaign_ids")
            if not acc.scope_readable(raw):
                # Round 131: kept exactly as stored, so it stays unreadable and
                # is never promoted into the whole account.
                b["campaign_ids"] = copy.deepcopy(raw)
                b["campaign_names"] = acc.campaign_names(nxt.get("campaign_names"))
            elif acc.campaign_scope(raw):
                b["campaign_ids"] = acc.campaign_scope(raw)
                b["campaign_names"] = acc.campaign_names(nxt.get("campaign_names"))
            b.update({"enabled": True, "status": "ok", "accounts": extras,
                      "unassigned": {"by": by, "at": at}})
            return b, taken
        b.update({field: "", "enabled": False, "status": NEVER_CONNECTED, "secret_ref": "",
                  "unassigned": {"by": by, "at": at}})
        b.pop("campaign_ids", None)
        b.pop("campaign_names", None)
        return b, taken
    for i, x in enumerate(extras):
        if cm.key(platform, x.get(field)) != key:
            continue
        had = acc.campaign_list(x.get("campaign_ids"))
        taken = {"key": key, "id": str(x.get(field) or ""), "role": "extra", "campaigns": had,
                 "secret_ref": str(x.get("secret_ref") or ""),
                 "unreadable": not acc.scope_readable(x.get("campaign_ids"))}
        if gone is not None and taken["unreadable"]:
            raise ValueError("its stored campaigns of that account cannot be read from the record, so none can be "
                             "released one by one; unassign the account from it instead")
        if gone is not None:
            left = [c for c in had if c not in gone]
            if left:
                extras[i] = {**x, "campaign_ids": left,
                             "campaign_names": {c: v for c, v in acc.campaign_names(x.get("campaign_names")).items()
                                                if c in left}}
                b["accounts"] = extras
                return b, dict(taken, campaigns=[c for c in had if c in gone], partial=True)
        extras.pop(i)
        b["accounts"] = extras
        return b, taken
    return b, None


def holders(docs, platform: str, key: str) -> tuple[dict, list]:
    """({campaign id: (slug, client name, campaign name)}, [(slug, client
    name) reading it whole]) for one account across the agency's client
    records.

    Round 131: a client whose stored campaigns of the account cannot be read
    holds it as a part under the key UNREADABLE + slug (see unreadable()):
    never whole, never free, so the agency's hold stays and the account is
    neither assigned whole nor split elsewhere. Never raises."""
    parts, whole = {}, []
    for d in docs or []:
        if not isinstance(d, dict):
            continue
        slug = str(d.get("slug") or "")
        for item in reads(d).get(platform, []):
            if item["key"] != key:
                continue
            if item.get("unreadable"):
                parts.setdefault(UNREADABLE + slug, (slug, str(d.get("name") or slug), ""))
            elif item["campaigns"]:
                for c in item["campaigns"]:
                    parts.setdefault(c, (slug, str(d.get("name") or slug), str(item["names"].get(c) or "")))
            else:
                whole.append((slug, str(d.get("name") or slug)))
    return parts, whole


def summary(split: list) -> str:
    """"Split: 3 campaigns to Acme, 2 to Beta" from [{name, n}]."""
    return _assign.split_text(split)


# ------------------------------------------------------------------ the warehouse

def recorded(dash, platform: str, account_digits: str, slugs: list, token: str) -> list[dict]:
    """[{id, name, last}] campaigns of one account in the last 90 days of the
    warehouse, read from this agency's own clients' rows only. Raises when
    the warehouse cannot be read (the page says so, never "none")."""
    if platform not in ("gads", "meta") or not account_digits.isdigit() or not slugs:
        return []   # round 149: Microsoft Ads lists its campaigns live (app._recorded_campaigns)
    table, col = ("gads_campaigns", "customer_id") if platform == "gads" else ("meta_campaigns", "account_id")
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    rows = dash._rows(  # noqa: SLF001
        f"SELECT campaign_id AS id, ANY_VALUE(campaign_name) AS name, CAST(MAX(date) AS STRING) AS last "
        f"FROM `{p}.{table}` WHERE {col} = @acct AND client_slug IN UNNEST(@slugs) "
        f"AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY) AND campaign_id IS NOT NULL "
        f"GROUP BY campaign_id ORDER BY last DESC LIMIT {MAX_CAMPAIGNS}",
        [dash._p("acct", account_digits), dash._parr("slugs", list(slugs))], token)  # noqa: SLF001
    out = []
    for r in rows or []:
        cid = acc.digits(r.get("id"))
        if cid and cid == str(r.get("id") or "").strip():
            out.append({"id": cid, "name": str(r.get("name") or "") or cid, "last": str(r.get("last") or "")[:10]})
    return out


# ------------------------------------------------------------------ the page

def picker_page(esc, *, oid: str, platform: str, row: dict, index: list, campaigns: list, parts: dict,
                whole: list, token: str, read_error: str = "", msg: str = "", bad: bool = False,
                live: bool = False) -> str:
    """Connect campaigns for one account, for every browser (no script): the
    account's recorded campaigns with checkboxes, who each is connected to,
    and a client to connect the selected ones to or release them from."""
    p = _assign.PLATFORMS[platform]
    base = f"/org/{esc(oid, quote=True)}/data/{platform}"
    ident = landing.connection_label(platform, row["id"])
    blocked = unreadable(parts)
    parts = campaign_parts(parts)
    split = {}
    for cid, (slug, name, _camp) in parts.items():
        split.setdefault(slug, {"name": name, "n": 0})["n"] += 1
    head = (f"<p><a class='backlink' href='{base}{_assign._q(esc, tab='assignments')}'>&larr; {esc(p['label'])} assignments</a></p>"  # noqa: SLF001
            f"<h1>Connect campaigns: {esc(row['name'])}</h1><p class='as-muted'>{esc(ident)}</p>"
            + _assign.notice(esc, msg, "bad" if bad else "info"))
    lead = ("<div class='as-card'><h2>Connect an account by campaign</h2>"
            f"<p>Give some campaigns of this {esc(p['noun'])} to one client and other campaigns to another. Each "
            "campaign is connected to one client at most. A client reads and reports only its own campaigns, "
            f"and changes to the {esc(p['noun'])} are made in {esc(p['label'])}, not from its workspace. The "
            f"{esc(p['noun'])} stays with this workspace and counts once on the bill.</p>"
            + (f"<p><b>{esc(summary(sorted(split.values(), key=lambda s: (-s['n'], s['name']))))}</b></p>"
               if split else "") + "</div>")
    if whole:
        names = ", ".join(n for _s, n in whole)
        return head + lead + (f"<p class='as-note as-note-bad'>This {esc(p['noun'])} is assigned whole to "
                              f"{esc(names)}. Unassign it there first to connect its campaigns one by one.</p>")
    if blocked:
        text = unreadable_text([n for _s, n in blocked])
        return head + lead + (f"<p class='as-note as-note-bad'>Nothing can be chosen here: {esc(text)}.</p>")
    listed = {c["id"]: c for c in campaigns}
    for cid, (_slug, _name, camp) in parts.items():
        if cid not in listed:
            listed[cid] = {"id": cid, "name": camp or cid, "last": ""}
    if read_error and not listed:
        what = f"The campaigns could not be listed from {esc(p['label'])}" if live else \
            "The recorded campaigns could not be read"
        return head + lead + (f"<p class='as-note as-note-bad'>{what} just now "
                              f"({esc(read_error)}), so nothing can be chosen. Reload in a moment.</p>")
    if not listed and live:
        # Round 149: Microsoft Ads lists the account's campaigns as they are
        # now, through the connection, so a new account can be split before
        # its first read.
        return head + lead + (f"<p class='as-note'>{esc(p['label'])} lists no campaigns in this {esc(p['noun'])}, so "
                              "there is nothing to choose yet.</p>")
    if not listed:
        return head + lead + (f"<p class='as-note'>No campaigns of this {esc(p['noun'])} are recorded in the last "
                              "90 days, so there is nothing to choose yet. Campaigns are listed here once the "
                              f"{esc(p['noun'])} has been read for a client of this workspace.</p>")
    rows = ""
    for c in sorted(listed.values(), key=lambda c: (c["id"] not in parts, c["name"].casefold(), c["id"])):
        held = parts.get(c["id"])
        who = esc(held[1]) if held else "<span class='as-muted'>Not connected</span>"
        seen = f" · last recorded {esc(_assign.day_label(c['last']))}" if c.get("last") else ""
        rows += (f"<tr><td class='as-c'><input type='checkbox' name='camp' value='{esc(c['id'], quote=True)}' "
                 f"aria-label='Select {esc(c['name'], quote=True)}'></td>"
                 f"<td class='as-tdname'><span class='as-name'>{esc(c['name'])}</span>"
                 f"<small>{esc(c['id'])}{seen}</small></td><td>{who}</td></tr>")
    opts = "".join(f"<option value='c:{esc(c['slug'], quote=True)}'>{esc(c['name'])}</option>" for c in index)
    warn = (f"<p class='as-note as-note-bad'>Some {'' if live else 'recorded '}campaigns could not be read just now "
            f"({esc(read_error)}); only the connected ones are listed.</p>") if read_error else ""
    return (head + lead + warn
            + f"<form method='post' action='{base}/campaigns' data-turbo='false' class='as-card'>"
            f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
            f"<input type='hidden' name='acct' value='{esc(row['digits'], quote=True)}'>"
            "<div class='as-scroll'><table class='as-table'><thead><tr><th class='as-c' scope='col'>"
            "<span class='as-hide'>Select</span></th><th scope='col'>Campaign</th><th scope='col'>Connected to</th>"
            f"</tr></thead><tbody>{rows}</tbody></table></div>"
            f"<label>Client<select name='to'><option value=''>Choose a client</option>{opts}</select></label>"
            "<div class='as-acts'><button type='submit' name='op' value='give' class='as-btn as-btn-go'>"
            "Connect the selected campaigns</button>"
            "<button type='submit' name='op' value='release' class='as-btn as-btn-quiet'>Release the selected "
            "campaigns</button></div>"
            "<p class='as-small'>Connect gives the selected campaigns to the chosen client. Release takes them off "
            "whichever client they are connected to; a client left with none of this account's campaigns stops "
            "reading it.</p></form>")


