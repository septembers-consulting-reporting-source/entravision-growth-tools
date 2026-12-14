"""Several accounts per client, and reading only some campaigns of an account
(round 130, Jefe: "one client, several accounts"; and, because Meta and TikTok
cap how many ad accounts an agency may make, "the priority should be account
but we can do campaign").

THE RECORD
A client's platform block keeps its main account where it always was
(gads.customer_id, meta.ad_account_id: the primary). Two optional additions:

    gads: {customer_id, secret_ref, mode, client_login_customer_id, ...,
           campaign_ids: ["111", "222"],        the primary read for these
                                                campaigns only
           campaign_names: {"111": "Brand"},    display only
           accounts: [{customer_id, secret_ref, mode,
                       client_login_customer_id, campaign_ids: [],
                       campaign_names: {}}]}    more accounts; an empty
                                                campaign_ids is the whole
                                                account
    meta: the same with ad_account_id (and no client_login_customer_id).

store._flatten whitelists them as gads_campaign_ids, gads_accounts,
meta_campaign_ids and meta_accounts (empty when absent), so a record without
them flattens exactly as before.

THE PIPELINE
A client that reads one whole account (no extras, no campaign ids) takes
exactly the path it always took. Any other client is expanded into account
views: a copy of the flat client with the account's own id, credential, mode
and manager, and `_campaign_ids`, so extract, auth and transform need no new
shape. Every view is read first; the rows are concatenated and published once
per client per report, because the loader's delete is keyed on the client and
two publications would wipe each other.

WHAT A PARTIAL READ MAY NOT DO
A client that reads only some campaigns of an account, or reads an account
beside its main one, gets no live write surface on it (write_refusal). The
account is shared with other clients or is not this client's own, so a
change made from here could touch what another client reads.

A stored scope that cannot be read (round 131, Codex's round 130 review)
An empty campaign list means the whole account, so a malformed stored scope
("123", a dict, a number, False, "", [""]) must never be read as empty: that
would widen a split client to every campaign of a shared account. The rule
is strict at use and carried at load:

  * campaign_scope() is the strict parser. None (never written) and an
    explicit empty list are the whole account; a list of ids (ints, or
    strings of 1 to 20 digits) is the scope; anything else raises ScopeError.
  * store._flatten and flat_accounts never raise (one bad record must not
    stop every client's run, since store.load_clients flattens every client).
    They carry a malformed scope as POISON, a non empty list holding a non
    numeric id, and a malformed `accounts` value as a POISON entry, so the
    signal survives to every use.
  * every access decision parses strictly: views() refuses a poison entry,
    an extra account without its own credential or not in client mode, and
    a views path client that names no account; campaign_ids_of, gaql_filter
    and meta_filtering refuse a poison scope (the read is refused);
    write_refusal answers with a refusal instead of raising; receipt_account
    never raises (a poison scope reads "<digits>:cx").
  * campaign_list stays as a tolerant helper for display and record editing
    only.

Pure: no network, no store, no other module of this package, so the portal
imports it as it is.
"""
from __future__ import annotations

import hashlib
import json
import re

# Round 149: Microsoft Ads, the same record (msads.account_id is the numeric
# AccountId every Microsoft call uses; customer_id and manager_customer_id say
# how it is reached, the way client_login_customer_id does on Google Ads).
ID_FIELD = {"gads": "customer_id", "meta": "ad_account_id", "msads": "account_id"}
FLAT_ID = {"gads": "gads_customer_id", "meta": "meta_ad_account_id", "msads": "msads_account_id"}
# How an msads account is reached: copied whole with the account, never from
# another account (round 131's rule for Google's manager).
MSADS_REACH = ("customer_id", "manager_customer_id", "identity_provider")
# Round 152b: the rest of an msads account's own record a view carries.
MSADS_OWN = ("time_zone", "account_number", "name", "currency", "auth_failed_at", "auth_failed_since")
PLATFORMS = tuple(ID_FIELD)

PART_REFUSAL = ("This client reads only some campaigns of that account, so changes to the account are not "
                "made from here. Make them in the ad platform, where the whole account is managed.")
EXTRA_REFUSAL = ("This client reads that account beside its main one, for reporting only, so changes to it are "
                 "not made from here. Make them from the client that reads it as its main account, or in the "
                 "ad platform.")
UNREADABLE_REFUSAL = ("The campaigns this client reads on that account cannot be read from its record, so changes "
                      "to the account are not made from here until the record is fixed.")
FOREIGN_REFUSAL = "That account is not one this client reads, so no change is made to it from here."
SAMPLE_REFUSAL = "This is a sample workspace, so no change is made to any live account from here."

# Round 131: the poison marker. A non empty list whose one id is not a number,
# so every strict use refuses it and nothing reads it as the whole account.
INVALID = "!invalid"
POISON = (INVALID,)
PLATFORM_LABEL = {"gads": "Google Ads", "meta": "Meta", "msads": "Microsoft Ads"}


class ScopeError(ValueError):
    """A stored campaign scope, or an account entry, that cannot be read from
    the client's record. Nothing is read, and nothing is written, for it."""


# ------------------------------------------------------------------ the record

def digits(value) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def campaign_list(value) -> list[str]:
    """A record's campaign ids as strings, in order, duplicates dropped.
    Tolerant, for display and record editing only (round 131): it reads a
    malformed value as empty, which means the whole account, so no access
    decision may use it. Reads, writes and holds use campaign_scope."""
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for v in value:
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return out


def _kind(value) -> str:
    """A value's type the way a sentence says it."""
    if value is None:
        return "blank"
    if isinstance(value, bool):
        return "a true or false value"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a piece of text"
    if isinstance(value, dict):
        return "a record"
    return f"a {type(value).__name__}"


def campaign_scope(value) -> list[str]:
    """The strict parser of a stored campaign scope (round 131). None (the
    field was never written) and an explicit empty list or tuple are the
    whole account: []. A list or tuple whose every element is an int (not a
    bool) or a string of 1 to 20 digits after strip gives the ids as strings,
    duplicates dropped, order kept. Anything else raises ScopeError: a
    string, a dict, a number, a bool, a list holding a blank, None or an id
    that is not a number, and the poison marker store._flatten carries."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ScopeError(f"the stored campaign scope is {_kind(value)}, not a list of campaign ids; nothing was "
                         "read for this account")
    out: list[str] = []
    for v in value:
        if v == INVALID:
            raise ScopeError("the campaigns this client reads on this account cannot be read from its record; "
                             "nothing was read for this account")
        if isinstance(v, bool) or not isinstance(v, (int, str)):
            raise ScopeError(f"a stored campaign id is {_kind(v)}, not a number; nothing was read for this account")
        s = str(v).strip()
        if not s:
            raise ScopeError("a stored campaign id is blank; nothing was read for this account")
        if not re.fullmatch(r"[0-9]{1,20}", s):
            raise ScopeError(f"campaign id {s[:24]!r} is not a number; nothing was read for this account")
        if s not in out:
            out.append(s)
    return out


def carried_scope(value) -> list[str]:
    """What the flat client keeps of a stored scope: the parsed ids when it
    is valid, else the poison marker. Never raises (store._flatten)."""
    try:
        return campaign_scope(value)
    except ScopeError:
        return list(POISON)


def scope_readable(value) -> bool:
    try:
        campaign_scope(value)
        return True
    except ScopeError:
        return False


def entries(block) -> list:
    """The raw `accounts` list of a platform block when it is a list (or a
    tuple), else []. Tolerant, for display and record editing; accounts_ok
    says whether the value was well formed."""
    value = (block or {}).get("accounts") if isinstance(block, dict) else None
    return list(value) if isinstance(value, (list, tuple)) else []


def accounts_ok(block) -> bool:
    """Is a platform block's `accounts` value absent or a list of entries?"""
    value = (block or {}).get("accounts") if isinstance(block, dict) else None
    return value is None or isinstance(value, (list, tuple))


def reads_several(block) -> bool:
    """Does a raw platform block read more than its one whole main account:
    extra accounts, a campaign scope, or a value of either that cannot be
    read (never mistaken for the whole account)? The raw record's twin of
    several()."""
    b = block if isinstance(block, dict) else {}
    ca, ac = b.get("campaign_ids"), b.get("accounts")
    return (ca is not None and not (isinstance(ca, (list, tuple)) and not ca)) or \
           (ac is not None and not (isinstance(ac, (list, tuple)) and not ac))


def campaign_names(value) -> dict:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v)[:200] for k, v in value.items() if str(k).strip()}


def _poison_entry(why: str) -> dict:
    return {INVALID: why}


def flat_accounts(block: dict, platform: str) -> list[dict]:
    """The extra accounts of one raw platform block, normalized for the flat
    client (store._flatten). Never raises (round 131): a malformed campaign
    scope is carried as POISON, and an `accounts` value that is not a list,
    or an entry that is not a record, as a poison entry that views() and
    write_refusal refuse. An entry that names no account is left out, as
    before: it reads nothing."""
    field = ID_FIELD[platform]
    if not isinstance(block, dict):
        return []
    raw = block.get("accounts")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        return [_poison_entry(f"the other accounts on the record are {_kind(raw)}, not a list")]
    out = []
    for x in raw:
        if not isinstance(x, dict):
            out.append(_poison_entry(f"one of the other accounts on the record is {_kind(x)}, not a record"))
            continue
        if not str(x.get(field) or "").strip():
            continue
        entry = {field: str(x.get(field) or "").strip(), "secret_ref": str(x.get("secret_ref") or ""),
                 "mode": str(x.get("mode") or ""), "campaign_ids": carried_scope(x.get("campaign_ids")),
                 "campaign_names": campaign_names(x.get("campaign_names"))}
        if platform == "gads":
            entry["client_login_customer_id"] = digits(x.get("client_login_customer_id"))
        if platform == "msads":
            for f in MSADS_REACH:
                entry[f] = digits(x.get(f)) if f != "identity_provider" else str(x.get(f) or "")
            # Round 152b: what reading the account on its own needs (its own
            # time zone for the report days) and its own sign in state, so
            # one account's failure is marked on that account, never on
            # the client's main one.
            for f in MSADS_OWN:
                entry[f] = str(x.get(f) or "")[:200]
        out.append(entry)
    return out


def several(client: dict, platform: str) -> bool:
    """Does this flat client read more than one whole account on the
    platform (extras, or only some campaigns)? False means today's path."""
    c = client or {}
    return platform in PLATFORMS and bool(c.get(f"{platform}_accounts") or c.get(f"{platform}_campaign_ids"))


def campaign_ids_of(view: dict, platform: str = "gads") -> list[str]:
    """The campaign ids a view is scoped to, parsed strictly: a scope that
    cannot be read raises ScopeError and the read is refused (a bad scope
    never reads the whole account). A flat client handed over as it is (no
    view) is scoped by its main account's campaigns, so no caller can read a
    split account whole by skipping views()."""
    v = view or {}
    return campaign_scope(v["_campaign_ids"] if "_campaign_ids" in v else v.get(f"{platform}_campaign_ids"))


def views(client: dict, platform: str) -> list[dict]:
    """The accounts one flat client reads on a platform, primary first, each
    as a copy of the client with that account's id, credential, mode and
    manager, and `_campaign_ids` (empty: the whole account; the poison marker
    when the stored scope cannot be read, which campaign_ids_of refuses). An
    account listed twice is read once.

    Round 131: raises ScopeError, and nothing is read, when the record's
    other accounts cannot be read (a poison entry), when an extra account
    has no credential of its own (it would be read through the client's
    fallback sign in or September's manager account) or is not in client
    mode, and when a client on the views path names no account at all."""
    c = dict(client or {})
    slug = str(c.get("client_slug") or "")
    label_ = PLATFORM_LABEL.get(platform, platform)
    out, seen = [], set()
    primary = str(c.get(FLAT_ID[platform]) or "").strip()
    if primary:
        seen.add(digits(primary))
        out.append(dict(c, _campaign_ids=carried_scope(c.get(f"{platform}_campaign_ids")), _account_role="primary"))
    extras = c.get(f"{platform}_accounts")
    if extras is None:
        extras = []
    if not isinstance(extras, (list, tuple)):
        raise ScopeError(f"the other {label_} accounts this client reads cannot be read from its record; nothing "
                         "was read")
    for x in extras:
        if not isinstance(x, dict) or INVALID in x:
            why = str(x.get(INVALID) or "") if isinstance(x, dict) else f"an entry is {_kind(x)}, not a record"
            raise ScopeError(f"the other {label_} accounts this client reads cannot be read from its record"
                             + (f" ({why})" if why else "") + "; nothing was read")
        d = digits(x.get(ID_FIELD[platform]))
        if not d or d in seen:
            continue
        seen.add(d)
        name = label({FLAT_ID[platform]: x.get(ID_FIELD[platform])}, platform)
        ref = str(x.get("secret_ref") or "").strip()
        mode = str(x.get("mode") or "").strip()
        # Review TR-152B-1: a Microsoft Ads account staff assigned on the
        # staff page is read the way its main account is, in manager mode
        # through September's agency sign in and the manager customer
        # recorded on it. Allowed only with that manager named; every other
        # extra account still needs its own client sign in.
        staff_mcc = platform == "msads" and mode == "mcc" and bool(digits(x.get("manager_customer_id")))
        if staff_mcc:
            pass
        elif not ref:
            raise ScopeError(f"the {label_} account {name} this client reads beside its main one has no sign in "
                             "of its own on the record, so it is not read through another one; nothing was read")
        if mode != "client" and not staff_mcc:
            raise ScopeError(f"the {label_} account {name} this client reads beside its main one is recorded "
                             + (f"with the mode {mode[:20]}" if mode else "with no mode")
                             + "; an account beside the main one is read only through its own client sign in, so "
                             "nothing was read")
        v = dict(c, _campaign_ids=carried_scope(x.get("campaign_ids")), _account_role="extra",
                 _cache_key=f"{slug}:{platform}:{d}")
        v[FLAT_ID[platform]] = str(x.get(ID_FIELD[platform]) or "")
        v[f"{platform}_secret_ref"] = ref
        v[f"{platform}_mode"] = mode
        if platform == "gads":
            v["gads_client_login_id"] = digits(x.get("client_login_customer_id"))
        if platform == "msads":
            v["msads_customer_id"] = digits(x.get("customer_id"))
            v["msads_manager_customer_id"] = digits(x.get("manager_customer_id"))
            v["msads_identity_provider"] = str(x.get("identity_provider") or "")
            for f in MSADS_OWN:
                v[f"msads_{f}"] = str(x.get(f) or "")[:200]
        out.append(v)
    if not out and several(c, platform):
        raise ScopeError(f"this client reads some {label_} campaigns but its record names no account to read "
                         "them from; nothing was read")
    return out


def label(view: dict, platform: str) -> str:
    """An account's number the way the platform writes it, for run lines."""
    d = digits((view or {}).get(FLAT_ID[platform]))
    if platform == "gads" and len(d) == 10:
        return f"{d[:3]}-{d[3:6]}-{d[6:]}"
    return f"act_{d}" if platform == "meta" and d else d


# ------------------------------------------------------------------ the reads

def gaql_filter(view: dict) -> str:
    """What a Google Ads query of a campaign scoped view appends; "" for a
    whole account, so its query is byte for byte what it always was."""
    ids = campaign_ids_of(view, "gads")
    return f" AND campaign.id IN ({', '.join(ids)})" if ids else ""


def meta_filtering(existing, view: dict):
    """The `filtering` parameter of a Meta read: the existing one unchanged
    (None stays None) for a whole account; with campaign ids, the existing
    filters plus {"field":"campaign.id","operator":"IN","value":[...]}."""
    ids = campaign_ids_of(view, "meta")
    if not ids:
        return existing
    base = json.loads(existing) if existing else []
    base.append({"field": "campaign.id", "operator": "IN", "value": ids})
    return json.dumps(base, separators=(",", ":"))


def _whole_digits(client: dict, platform: str) -> str:
    return str((client or {}).get(FLAT_ID[platform]) or "").strip().replace("act_", "").replace("-", "")


def receipt_account(client: dict, platform: str) -> str:
    """How a collection receipt names what a read covered (load_bq's
    `account:` part). One whole account: its number, exactly as before.
    Otherwise every account read, sorted and joined by commas; an account
    read for some campaigns carries ":c" and a short digest of its sorted
    campaign ids, so a changed campaign set is a different read and older
    receipts do not vouch for it. portal/coverage.py builds the same
    string from the record (account_of).

    Round 131: never raises. A scope that cannot be read carries ":cx" (no
    receipt of a real campaign set vouches for it) and other accounts that
    cannot be read add the token "x"."""
    if not several(client, platform):
        return _whole_digits(client, platform)
    c = client or {}
    tokens, seen = set(), set()
    listed = [(c.get(FLAT_ID[platform]), c.get(f"{platform}_campaign_ids"))]
    extras = c.get(f"{platform}_accounts")
    if extras is not None and not isinstance(extras, (list, tuple)):
        tokens.add("x")
        extras = []
    for x in extras or []:
        if not isinstance(x, dict) or INVALID in x:
            tokens.add("x")
            continue
        listed.append((x.get(ID_FIELD[platform]), x.get("campaign_ids")))
    for account, scope in listed:
        d = digits(account)
        if not d or d in seen:
            continue
        seen.add(d)
        try:
            ids = sorted(campaign_scope(scope), key=lambda s: (len(s), s))
        except ScopeError:
            tokens.add(f"{d}:cx")
            continue
        tokens.add(d if not ids else f"{d}:c{hashlib.sha256(','.join(ids).encode()).hexdigest()[:8]}")
    return ",".join(sorted(tokens))


# ------------------------------------------------------------------ the write fence

def write_refusal(client: dict, platform: str, account: str = "") -> str:
    """Why a live change to this platform's account may not be made for this
    client, or "". The one helper every write door asks (src/write/guards,
    the portal's Manage, Budgets, Meta Manage, bid modifiers, customer lists
    and conversion writes). A client that reads its one account whole gets
    "" exactly as before. `account`, when given, is the account the change
    would touch.

    Round 131: never raises. A stored scope, or other accounts, that cannot
    be read refuse the change (UNREADABLE_REFUSAL), and so does an account
    the client does not read at all (FOREIGN_REFUSAL)."""
    c = client or {}
    # Round 509: a sample workspace never writes. A frozen demo copy of a real
    # client (scripts/clone_client_demo.py) keeps that client's account ids.
    if c.get("sample") in (True, "true", "True"):
        return SAMPLE_REFUSAL
    if platform not in PLATFORMS:
        return ""
    if not scope_readable(c.get(f"{platform}_campaign_ids")):
        return UNREADABLE_REFUSAL
    if campaign_scope(c.get(f"{platform}_campaign_ids")):
        return PART_REFUSAL
    extras = c.get(f"{platform}_accounts")
    if extras is None:
        extras = []
    if not isinstance(extras, (list, tuple)) or any(not isinstance(x, dict) or INVALID in x for x in extras):
        return UNREADABLE_REFUSAL
    want = digits(account)
    if not want:
        return ""
    primary = digits(c.get(FLAT_ID[platform]))
    if want == primary:
        return ""
    for x in extras:
        if digits(x.get(ID_FIELD[platform])) == want:
            if not scope_readable(x.get("campaign_ids")):
                return UNREADABLE_REFUSAL
            return PART_REFUSAL if campaign_scope(x.get("campaign_ids")) else EXTRA_REFUSAL
    return FOREIGN_REFUSAL
