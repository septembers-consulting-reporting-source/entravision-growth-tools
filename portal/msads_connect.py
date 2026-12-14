"""Microsoft Ads connection (round 149): the parts of the sign in that need
no Flask.

Jefe, Oct 5 2026: the Microsoft Ads connection has exactly the same blueprint
as Google Ads, no deviation. So the screens and the rules are Google's own
(the client's Connect button and its account chooser, the agency's kept
connections and per platform Assignments, the manager sign in), and this
module only holds what Microsoft makes different:

  * Two ways to sign in. Microsoft Advertising accepts its own sign in
    (Microsoft identity platform, authority "common", scopes openid
    offline_access https://ads.microsoft.com/msads.manage) and a Google
    account's sign in (scopes openid email profile, every later call carrying
    IdentityProvider: Google). A client whose Microsoft Ads login is a Google
    identity cannot connect without the second. The refresh token goes to
    Secret Manager either way, under the same names; the record says which
    identity it is (identity_provider "microsoft" or "google").
  * Accounts are found in two steps: the user's own accounts (GetUser), then
    every account linked to each customer it has a role on
    (GetLinkedAccountsAndCustomersInfo). An account reached through another
    customer is read through that manager customer (manager_customer_id, the
    role Google's login customer plays); an account its own customer owns is
    direct.
  * An account has two numbers: the numeric AccountId every call uses (what
    the record and the ledger key on) and the Number Microsoft shows people
    (display only).

The calls themselves are src/msads_api.py's (builder B). Nothing here reads
the network or the store; app.py does the routes, the reads and the writes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re

AUTH_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
SCOPE = "openid offline_access https://ads.microsoft.com/msads.manage"
GOOGLE_SCOPE = "openid email profile"
REDIRECT_PATH = "/connect/microsoft/callback"
# A Google sign in for Microsoft Ads lands where every Google sign in of the
# portal lands, so no new address has to be registered with Google; its state
# names what it is for.
GOOGLE_REDIRECT_PATH = "/oauth/google/callback"

# Secret Manager names (values only there, names only in Firestore).
SECRET_CLIENT_ID = "msads-client-id"
SECRET_CLIENT_SECRET = "msads-client-secret"
SECRET_DEV_TOKEN = "msads-developer-token"
SECRET_AGENCY_REFRESH = "msads-agency-refresh-token"   # the twin of gads-agency-refresh-token


def client_secret_name(slug: str) -> str:
    """A client's own sign in (client mode), the twin of gads-refresh-<slug>."""
    return f"msads-refresh-{slug}"


# OAuth state suffixes. The Microsoft callback reads its own; the Google
# callback tells a Microsoft Ads sign in apart by these.
WANT_CLIENT = "msads"          # /connect/microsoft/<slug>
WANT_CLIENT_GOOGLE = "msadsg"  # /connect/microsoft/<slug>/google
WANT_AGENCY = "agmsads"        # September's own manager sign in (admin)
WANT_AGENCY_GOOGLE = "agmsadsg"
WANT_ORG_GOOGLE = "orgmsads"   # an agency's connection, Google identity
PROVIDERS = ("microsoft", "google")

# Account statuses that are listed (AccountLifeCycleStatus). Google lists
# only ENABLED accounts under a manager; Microsoft's nearest are an active
# account, one its owner paused and one waiting to start. Draft, Inactive and
# Suspended accounts are not listed.
LISTED_STATUS = ("active", "pause", "paused", "pending", "")
MANAGER_CAP, ACCOUNT_CAP = 20, 3100

# Words that mean the sign in itself is gone (Microsoft's own answers and the
# OAuth error words the Google reads already use). Microsoft codes 105, 106,
# 109 and 2003 are sign in failures (CONTRACT.md); builder B's errors carry
# them in their text.
SIGNED_OUT_WORDS = ("invalid_grant", "interaction_required", "AuthenticationTokenExpired", "InvalidCredentials",
                    "UserIsNotAuthorized", "Token has been expired or revoked", "UNAUTHENTICATED",
                    "code 105", "code 106", "code 109", "code 2003", "(105)", "(106)", "(109)", "(2003)")


def digits(value) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def signed_out(exc: BaseException) -> bool:
    """Is this failure the sign in's own (a reconnect fixes it)?"""
    if type(exc).__name__ in ("AuthFailure", "SignInFailed"):
        return True
    text = str(exc)
    return any(w in text for w in SIGNED_OUT_WORDS)


def account(a: dict, manager: str = "") -> dict | None:
    """One account as the portal records it, or None when it has no id or
    is not listed. `manager` is the customer the sign in reached it through;
    it is kept only when that customer is not the account's own."""
    if not isinstance(a, dict):
        return None
    aid = digits(a.get("id"))
    status = str(a.get("status") or "").strip()
    if not aid or status.lower() not in LISTED_STATUS:
        return None
    cust = digits(a.get("customer_id"))
    via = digits(manager)
    via = via if via and via != cust else ""
    return {"id": aid, "number": str(a.get("number") or "").strip()[:40], "name": str(a.get("name") or "")[:200],
            "customer_id": cust, "login": via, "manager_customer_id": via,
            "currency": str(a.get("currency") or "")[:8], "time_zone": str(a.get("time_zone") or "")[:60],
            "status": status[:20], "manager": False}


def customers_of(user) -> list[str]:
    """The customer ids a GetUser answer gives this sign in a role on, in
    Microsoft's order, once each, at most MANAGER_CAP. Reads msads_api's own
    get_user shape (round 149 corrections, Tech B1 / Sec B1): customer_roles
    [{customer_id, role_id, account_ids, linked_account_ids}], then the
    user's own customer_id. GetUser gives no customer names."""
    user = user if isinstance(user, dict) else {}
    out = []
    for r in user.get("customer_roles") or []:
        cid = digits((r or {}).get("customer_id") if isinstance(r, dict) else "")
        if cid and cid not in out:
            out.append(cid)
    own = digits(user.get("customer_id"))
    if own and own not in out:
        out.append(own)
    return out[:MANAGER_CAP]


def role_accounts(user) -> list[tuple[str, str]]:
    """(account id, customer id of the role that reaches it) for every account
    a GetUser role names, own and linked, once each."""
    user = user if isinstance(user, dict) else {}
    out, seen = [], set()
    for r in user.get("customer_roles") or []:
        if not isinstance(r, dict):
            continue
        cid = digits(r.get("customer_id"))
        for a in list(r.get("account_ids") or []) + list(r.get("linked_account_ids") or []):
            aid = digits(a)
            if aid and aid not in seen:
                seen.add(aid)
                out.append((aid, cid))
    return out


def discover(api, token: str, provider: str) -> tuple[list[dict], str]:
    """Every Microsoft Ads account this sign in can use: the accounts linked
    to each customer it has a role on (GetLinkedAccountsAndCustomersInfo,
    with each account's details), then any account a role names that no
    customer listed (GetAccount). Returns (accounts, error in plain words).

    Round 149 corrections: reads msads_api.get_user's real shape (Tech B1),
    and never hides what could not be read (Sec S2): an account whose
    details could not be read, or a customer whose links could not be read,
    is named in the error while every other account is returned. So an error
    beside accounts is a partial read the page shows; an error with no
    accounts is the read failing."""
    try:
        user = api.get_user(token, provider)
    except Exception as exc:  # noqa: BLE001 - said on the screen, in Microsoft's words
        return [], f"{type(exc).__name__}: {str(exc)[:300]}"
    out, seen, unread, bad = [], set(), 0, []

    def add(a, manager=""):
        rec = account(a, manager)
        if rec and rec["id"] not in seen and len(out) < ACCOUNT_CAP:
            seen.add(rec["id"])
            out.append(rec)
    listed = set()
    for cid in customers_of(user):
        try:
            linked = api.linked_accounts(token, provider, cid)
        except Exception as exc:  # noqa: BLE001 - named below; the other customers are still listed
            bad.append(f"customer {cid} ({type(exc).__name__}: {str(exc)[:160]})")
            continue
        missed = list(getattr(linked, "unread", None) or [])
        unread += len(missed)
        listed.update(digits(x) for x in missed)   # counted once, not asked for again
        for a in linked or []:
            listed.add(digits((a or {}).get("id")) if isinstance(a, dict) else "")
            add(a, cid)
    getter = getattr(api, "get_account", None)
    for aid, cid in role_accounts(user):
        if aid in listed or aid in seen or getter is None or len(out) >= ACCOUNT_CAP:
            continue
        try:
            add(getter(token, provider, aid), cid)
        except Exception:  # noqa: BLE001 - counted, never guessed
            unread += 1
    errs = []
    if unread:
        errs.append(api.unread_text(unread) if hasattr(api, "unread_text") else
                    f"{unread} account{'s' if unread != 1 else ''} could not be read")
    if bad:
        errs.append("Microsoft Ads could not list the accounts of " + "; ".join(bad[:3]))
    return out, ". ".join(errs)


def label(acct: dict) -> str:
    """"Acme Search · Number F123AB · id 1234567" for a chooser line."""
    bits = [str(acct.get("name") or "") or f"Account {acct.get('id')}"]
    if acct.get("number"):
        bits.append(f"Number {acct['number']}")
    bits.append(f"id {acct.get('id')}")
    if acct.get("login"):
        bits.append(f"through manager customer {acct['login']}")
    return " · ".join(bits)


# ------------------------------------------------------------------ the pick
# The account chooser posts the chosen account back with how it is reached
# and whose sign in it is. Signed, so a forged form cannot record another
# identity provider or manager for the token the callback stored.

PICK_FIELDS = ("id", "number", "name", "customer_id", "login", "currency", "time_zone")


def pick_value(secret: str, slug: str, acct: dict, provider: str) -> str:
    if not secret:
        return ""
    body = {k: str(acct.get(k) or "") for k in PICK_FIELDS}
    body["p"] = provider if provider in PROVIDERS else "microsoft"
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).decode()
    raw = raw.rstrip("=")
    sig = hmac.new(secret.encode(), f"msads-pick|{slug}|{raw}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{raw}.{sig}"


def pick_read(secret: str, slug: str, value) -> dict | None:
    """The account a signed pick names, with `provider`; None when it is not
    one this portal signed for this client."""
    text = str(value or "")
    if not secret or "." not in text or len(text) > 2000:
        return None
    raw, sig = text.rsplit(".", 1)
    want = hmac.new(secret.encode(), f"msads-pick|{slug}|{raw}".encode(), hashlib.sha256).hexdigest()[:32]
    if not re.fullmatch(r"[0-9a-f]{32}", sig) or not hmac.compare_digest(sig.encode(), want.encode()):  # round 404: text that is not hex is refused, never a 500
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(body, dict) or not digits(body.get("id")) or body.get("p") not in PROVIDERS:
        return None
    out = {k: str(body.get(k) or "") for k in PICK_FIELDS}
    out["id"] = digits(out["id"])
    out["customer_id"], out["login"] = digits(out["customer_id"]), digits(out["login"])
    out["provider"] = body["p"]
    return out


def details(acct: dict, provider: str) -> dict:
    """What store.set_connection(slug, "msads", details=...) records beside the account."""
    return {"account_number": str(acct.get("number") or ""), "customer_id": digits(acct.get("customer_id")),
            "manager_customer_id": digits(acct.get("login") or acct.get("manager_customer_id")),
            "name": str(acct.get("name") or ""), "currency": str(acct.get("currency") or ""),
            "time_zone": str(acct.get("time_zone") or ""),
            "identity_provider": provider if provider in PROVIDERS else "microsoft"}


# ------------------------------------------------------------------ who signed in

def id_claims(id_token) -> dict:
    """The claims of an ID token the token endpoint has just returned (over
    TLS, in exchange for our client secret, so its signature is not checked
    again: the same reasoning as app._id_token_email)."""
    try:
        part = str(id_token or "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:  # noqa: BLE001
        return {}
    return claims if isinstance(claims, dict) else {}


def microsoft_identity(id_token, client_id: str) -> tuple[str, str]:
    """(identity, label) of a Microsoft sign in: the account's object id in
    its tenant names the identity (it never changes, unlike a mailbox), the
    sign in name labels it. ("", "") when the token is not for our app."""
    c = id_claims(id_token)
    if not c or not client_id or str(c.get("aud") or "") != str(client_id):
        return "", ""
    oid, tid = str(c.get("oid") or "").strip(), str(c.get("tid") or "").strip()
    name = str(c.get("preferred_username") or c.get("email") or c.get("name") or "").strip()[:120]
    if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", oid or "-"):
        return "", name
    return f"microsoft:{tid}:{oid}", name


# ------------------------------------------------------------------ the chooser

def chooser(esc, *, slug: str, key: str, accounts: list, provider: str, secret: str, error: str = "") -> str:
    """The client's account chooser after a sign in: Google's own page with
    the Microsoft Ads group (a radio per account, the first chosen)."""
    via = "Google account" if provider == "google" else "Microsoft account"
    retry = f"/connect/microsoft/{esc(slug, quote=True)}" + ("/google" if provider == "google" else "") + \
        f"?k={esc(key, quote=True)}"
    if not accounts:
        why = (f"<p class='muted'>No Microsoft Ads account could be listed. {esc(error)}</p>" if error else
               f"<p class='muted'>Access was granted, and this {via} can see no Microsoft Ads account. That usually "
               "means the wrong account was used at the sign in step, or the account has not been linked to the "
               "manager account yet.</p>")
        return ("<div class='card'><h2>Connected, but nothing to select</h2>" + why
                + f"<a class='btn' href='/c/{esc(slug, quote=True)}?k={esc(key, quote=True)}&tab=connections'>Back to "
                  "connections</a> "
                + f"<a target='_blank' rel='noopener' href='{retry}'>Try a different {via}</a></div>")
    rows = ""
    for i, a in enumerate(accounts):
        rows += (f"<label class='pick'><input type='radio' name='msads_choice' "
                 f"value='{esc(pick_value(secret, slug, a, provider), quote=True)}'{' checked' if i == 0 else ''}> "
                 f"<b>{esc(a.get('name') or ('Account ' + a['id']))}</b>"
                 f"<span class='muted'> Microsoft Ads account &middot; "
                 + (f"Number {esc(a['number'])} &middot; " if a.get("number") else "")
                 + f"id {esc(a['id'])}"
                 + (f" &middot; through manager customer {esc(a['login'])}" if a.get("login") else "")
                 + "</span></label>")
    return ("<div class='card'><h2>Choose what to connect</h2>"
            f"<p class='muted'>Signed in with a {via}. These are the Microsoft Ads accounts this sign in can read.</p>"
            + (f"<p class='warn'>Not everything could be listed: {esc(error)}. Try again in a minute to see the "
               "rest.</p>" if error else "")
            + f"<form method='post' action='/select/{esc(slug, quote=True)}?k={esc(key, quote=True)}'>"
            "<h3 style='margin:16px 0 4px'>Microsoft Ads account</h3>"
            "<p class='muted' style='margin-top:0'>The account this client's spend is read from.</p>"
            f"{rows}<button class='btn' type='submit'>Connect selected</button></form></div>")


# ------------------------------------------------------------------ round 150: the staff page

# Microsoft's AccountLifeCycleStatus in plain words, with what it means for
# our reads (shown on hover). Microsoft writes a paused account "Pause".
#   https://learn.microsoft.com/en-us/advertising/customer-management-service/accountlifecyclestatus?view=bingads-13
STATUS_WORDS = {
    "active": ("Active", "Serving in Microsoft Advertising. Its numbers are read every day."),
    "pause": ("Paused", "Paused in Microsoft Advertising, so no ads serve. Its history is still read, and new days "
                        "read as zero spend until it runs again."),
    "paused": ("Paused", "Paused in Microsoft Advertising, so no ads serve. Its history is still read, and new days "
                         "read as zero spend until it runs again."),
    "pending": ("Pending", "Waiting to start in Microsoft Advertising, usually for billing or review. Reads begin when "
                           "it starts serving."),
    "draft": ("Draft", "Not finished in Microsoft Advertising. There is nothing to read yet."),
    "inactive": ("Inactive", "Closed in Microsoft Advertising. Its history can still be read."),
    "suspended": ("Suspended", "Stopped by Microsoft Advertising. Its history can still be read."),
}


def status_word(raw) -> tuple[str, str]:
    """(word, what it means for our reads) for Microsoft's account status."""
    key = str(raw or "").strip().lower()
    if key in STATUS_WORDS:
        return STATUS_WORDS[key]
    return (str(raw or "").strip()[:20] or "Unknown", "Microsoft did not say this account's status.")


def customer_label(cid, names: dict | None = None) -> str:
    """"Septembers Enterprise (253944786)", or "Customer 253944786" when
    Microsoft gave no name."""
    cid = digits(cid)
    name = str((names or {}).get(cid) or "").strip()
    return f"{name} ({cid})" if name else f"Customer {cid}"


# Jefe, Oct 7 2026: "Septembers Enterprise is a MCC, therefore it will not be
# assigned to a client." Microsoft listed it as account id 151829094 under
# customer 253944786 with no field that marks it, so this is his decision,
# recorded by account id (never by name). Staff can mark others on the page.
DECIDED_MANAGER_ACCOUNTS = {"151829094": "Jefe, Oct 7 2026"}


def managing_customers(listings: dict) -> set:
    """The customers Microsoft shows managing other customers' accounts:
    {customer id: that customer's GetLinkedAccountsAndCustomersInfo answer}
    in, the ids out. A customer manages when its hierarchy lists an account
    another customer owns (ParentCustomerId), or another customer, or when
    any listed account names it in LinkedAgencies. Documented fields only;
    a name never decides."""
    out = set()
    for cid, rows in (listings or {}).items():
        cid = digits(cid)
        for a in rows or []:
            owner = digits((a or {}).get("customer_id")) if isinstance(a, dict) else ""
            if owner and owner != cid:
                out.add(cid)
            for ag in (a or {}).get("linked_agencies") or [] if isinstance(a, dict) else []:
                if digits(ag):
                    out.add(digits(ag))
        for c in getattr(rows, "customers", None) or []:
            if digits((c or {}).get("id")) not in ("", cid):
                out.add(cid)
    return out


def manager_reason(acct: dict, managers: set, marks: dict | None = None) -> str:
    """Why this account is a manager's own and never assignable ("" when it
    is a client account). A staff mark decides first ("client" undoes the
    field rule for an account the manager owns on a client's behalf), then
    Jefe's recorded decision, then Microsoft's fields: an account owned by a
    customer that manages others, with no agency linked to it, is that
    manager's own account."""
    aid = digits(acct.get("id"))
    if aid in DECIDED_MANAGER_ACCOUNTS:   # Jefe's decision: no staff mark undoes it (review TR-150A-1)
        return f"Manager account ({DECIDED_MANAGER_ACCOUNTS[aid]})"
    mark = (marks or {}).get(aid) or {}
    kind = mark.get("kind") if isinstance(mark, dict) else ""
    if kind == "client":
        return ""
    if kind == "manager":
        who = str(mark.get("by") or "staff")
        return f"Marked as a manager account by {who}"
    owner = digits(acct.get("customer_id"))
    agencies = [x for x in acct.get("linked_agencies") or [] if digits(x)]
    if managers is None:
        # Review SR-150A-1: a list recorded before round 150 has not had the
        # field rule run. An account its own listing customer owns stays
        # unassignable until Fetch accounts has checked it (fail closed).
        if owner and owner == via_of(acct) and not agencies:
            return "Not checked for a manager account yet; use Fetch accounts"
        return ""
    if owner and owner in managers and not agencies:
        return "Owned by a manager customer that manages other accounts, with no agency linked to it"
    # Codex C150-01: a read that did not finish proves nothing; known managers
    # are named above, the rest wait for a complete read or a staff mark.
    if acct.get("manager_check_pending") and (not owner or owner == via_of(acct)) and not agencies:
        return "Manager check incomplete; use Fetch accounts before assigning this account"
    return ""


def via_of(acct: dict) -> str:
    """The customer an account was listed through (its group on the page)."""
    return digits(acct.get("via") or acct.get("login") or acct.get("customer_id"))


def admin_rows(esc, accounts: dict, holders: dict, clients: list, action: str, ak: str, *,
               names: dict | None = None, managers: set | None = None, marks: dict | None = None,
               only: str = "", auto: dict | None = None) -> str:
    """The rows of September's own Microsoft Ads assignments page (the twin
    of /admin/gads-assignments), round 150: one table of every account the
    sign in reaches, grouped by the customer each is reached through
    ("<name> (<id>)" headings). A manager's own account is shown in its
    group heading, never with an Assign control. `only` narrows to one
    customer (a filter, never a step)."""
    names, marks, auto = names or {}, marks or {}, auto or {}
    groups: dict[str, list] = {}
    for a in accounts.values():
        v = via_of(a)
        if only and v != digits(only):
            continue
        groups.setdefault(v, []).append(a)
    out = ""
    order = sorted(groups, key=lambda v: (customer_label(v, names).casefold(), v))
    for v in order:
        rows = sorted(groups[v], key=lambda a: (a.get("first_seen") or "", str(a.get("name") or "")), reverse=True)
        own = [a for a in rows if manager_reason(a, managers, marks)]
        rest = [a for a in rows if not manager_reason(a, managers, marks)]
        kind = "Manager" if (own or v in (managers or set())) else "Customer"
        own_txt = "".join(
            f"<span class='ms-own' title='{esc(manager_reason(a, managers, marks), quote=True)}'>"
            f"{esc(str(a.get('name') or ''))} &middot; "
            + (f"Number {esc(str(a.get('number')))} &middot; " if a.get("number") else "")
            + f"id {esc(digits(a.get('id')))} &middot; not assignable"
            + (f" &middot; <b class='warn'>still assigned to {esc(holders[digits(a.get('id'))][1])}; unassign it there"
               "</b>" if digits(a.get("id")) in holders else "")
            + ("" if digits(a.get("id")) in DECIDED_MANAGER_ACCOUNTS or managers is None
               else _mark_form(esc, a, "client", action, ak, "This is a client account")) + "</span>" for a in own)
        out += (f"<tr class='ms-group' data-customer='{esc(v, quote=True)}'><th colspan='6' scope='rowgroup'>"
                f"<span class='ms-kind'>{kind}</span> {esc(customer_label(v, names))}"
                + (f"<br><small class='muted'>Manager account: {own_txt}</small>" if own else "")
                + "</th></tr>")
        if not rest:
            out += ("<tr><td colspan='6' class='muted'>No client accounts are linked through this customer yet."
                    "</td></tr>")
        for a in rest:
            out += _row(esc, a, holders, clients, action, ak, names, auto.get(digits(a.get("id"))) or "")
    return out


def _mark_form(esc, a: dict, kind: str, action: str, ak: str, label: str) -> str:
    aid = digits(a.get("id"))
    return (f" <form method='post' style='display:inline' action='{action}?k={ak}'>"
            f"<input type='hidden' name='aid' value='{aid}'><input type='hidden' name='t' value='mark'>"
            f"<input type='hidden' name='kind' value='{kind}'>"
            f"<button class='btn ghost' type='submit'>{esc(label)}</button></form>")


def _row(esc, a: dict, holders: dict, clients: list, action: str, ak: str, names: dict, hint: str) -> str:
    aid = digits(a.get("id"))
    held = holders.get(aid)
    word, means = status_word(a.get("status"))
    if held:
        state = "<span class='setstate ok'>Assigned</span>"
        act = (f"<b>{esc(held[1])}</b> <form method='post' style='display:inline' action='{action}?k={ak}'>"
               f"<input type='hidden' name='aid' value='{aid}'>"
               f"<input type='hidden' name='slug' value='{esc(held[0], quote=True)}'>"
               "<input type='hidden' name='t' value='unassign'>"
               "<button class='btn ghost' type='submit'>Unassign</button></form>")
    else:
        state = "<span class='setstate warn'>Unassigned</span>"
        act = assign_control(esc, action=action, ak=ak, field="aid", value=aid, name=str(a.get("name") or ""),
                             clients=clients, hint=hint)
        act += _mark_form(esc, a, "manager", action, ak, "Mark as manager")
    own = digits(a.get("customer_id"))
    sub = []
    if a.get("number"):
        sub.append(f"Number {esc(str(a.get('number')))}")
    sub.append(f"id {aid}")
    if own and own != via_of(a):
        sub.append(f"owned by {esc(customer_label(own, names))}")
    return (f"<tr><td><b>{esc(str(a.get('name') or ''))}</b><br><span class='muted'>{' &middot; '.join(sub)}</span></td>"
            f"<td data-l='Status'><span title='{esc(means, quote=True)}' class='ms-status'>{esc(word)}</span></td>"
            f"<td data-l='Currency'>{esc(str(a.get('currency') or ''))}</td>"
            f"<td data-l='First seen'>{esc(str(a.get('first_seen') or ''))}</td>"
            f"<td>{state}</td><td>{act}</td></tr>")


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


def assign_control(esc, *, action: str, ak: str, field: str, value: str, name: str, clients: list,
                   hint: str = "") -> str:
    """Round 150, both staff pages (Google and Microsoft): Assign to an
    existing client, or New client (a small popup with the account's name,
    editable). Without scripts the select and the New client form both
    still post."""
    opts = ("<option value=''>Assign to&hellip;</option><option value='__new__'>New client&hellip;</option>"
            + "".join(f"<option value='{esc(s, quote=True)}'>{esc(n)}</option>" for s, n in clients))
    did = f"nc-{field}-{esc(value, quote=True)}"
    return (f"<form method='post' action='{action}?k={ak}' class='st-assign'>"
            f"<input type='hidden' name='{field}' value='{esc(value, quote=True)}'>"
            f"<select name='slug' aria-label='Assign {esc(name, quote=True)} to a client' "
            f"onchange=\"if(this.value==='__new__'){{this.value='';var d=document.getElementById('{did}');"
            f"if(d&&d.showModal){{d.showModal();}}else if(d){{d.setAttribute('open','');}}}}"
            f"else if(this.value){{this.form.requestSubmit();}}\">{opts}</select>"
            "<noscript><button class='btn'>Assign</button></noscript></form>"
            + (f"<br><small class='muted'>{esc(hint)}</small>" if hint else "")
            + f"<dialog id='{did}' class='st-new' aria-labelledby='{did}-h' "
            "onclick=\"if(event.target===this){this.close();}\">"
            f"<form method='post' action='{action}?k={ak}'>"
            f"<h3 id='{did}-h'>New client</h3><input type='hidden' name='{field}' value='{esc(value, quote=True)}'>"
            "<input type='hidden' name='slug' value='__new__'>"
            f"<label>Company name<input type='text' name='name' value='{esc(name, quote=True)}' maxlength='60' "
            "required></label>" + _vfield(f"nc-{field}-{value}-v")
            + "<p class='muted'>Creates the client and assigns this account to it.</p>"
            "<div class='st-acts'><button type='button' class='btn ghost' "
            "onclick=\"var d=this.closest('dialog');if(d.close){d.close();}else{d.removeAttribute('open');}\">Cancel"
            "</button><button type='submit' class='btn'>Create and assign</button></div></form></dialog>")


def exact_match(name: str, clients: list, taken: set) -> tuple[str, str]:
    """The agency tab's exact name rule (assignments.auto_match) for the staff
    pages: (slug, "") when exactly one client carries this account's name,
    capitals and spacing aside, and reads no account of this platform yet
    (`taken`: slugs that do); ("", why) otherwise, why "" when no client has
    the name."""
    want = re.sub(r"\s+", " ", str(name or "")).strip().casefold()
    if not want:
        return "", ""
    same = [(s, n) for s, n in clients if re.sub(r"\s+", " ", str(n or "")).strip().casefold() == want]
    if not same:
        return "", ""
    if len(same) > 1:
        return "", f"{len(same)} clients are named {name}, so it was not matched"
    if same[0][0] in taken:
        return "", f"{same[0][1]} already reads an account here, so it was not matched"
    return same[0][0], ""


e = html.escape
