"""Firestore control plane. The permanent replacement for the registry sheet.

WHY THIS EXISTS
A spreadsheet cannot receive an OAuth callback. That is the whole reason to
move, and it is structural rather than cosmetic: to get the Windsor experience
(log in, pick an account from a dropdown, done) something has to be listening at
a URL when Google redirects back, and then write what it learned. A sheet cannot.

THE SECRET POINTER PATTERN
This database never holds a credential. Not once, not encrypted, not "just for
now". It holds a POINTER: the string name of a Secret Manager secret.

    Firestore   ga4: {mode: "client", secret_ref: "gads-refresh-example_client"}
    Secret Mgr  gads-refresh-example_client  ->  the actual refresh token

A long lived Google refresh token is standing access to a client's ad account.
Secret Manager gives IAM scoped reads, an audit log entry for every access,
versioning, and managed encryption keys. A Firestore document gives none of
that. Anyone with database read would hold every client's account. So the token
goes in one place and stays there, and the database only ever knows its name.

SHAPE
One document per client, id = slug, in the `clients` collection.

    {
      slug, name, active,
      ga4:  {enabled, property_id, mode, secret_ref, connected_email,
             connected_at, status, last_verified, note},
      gads: {enabled, customer_id, login_customer_id, mode, secret_ref, ...},
      meta: {enabled, ad_account_id, primary_action, mode, secret_ref,
             expires_at, ...},
      alerts: {channel, target},
      write:  {enabled, budget_ceiling_micros},
      looker_url,
    }

Per platform rather than flat, because connection state (who authorised it, when,
is it still good) is inherently per platform. A client can have a healthy GA4
connection and a dead Meta one, and the system has to be able to say so.

INTERFACE
`load_clients()` returns the same flat dicts `registry.load_clients()` returned,
so extract, transform and main need no changes at all. That is deliberate: this
is a swap of the control plane, not a rewrite of the pipeline.
"""

from __future__ import annotations

import datetime as dt
import copy
import re
import threading
import time
from collections import OrderedDict

from . import accounts, config

# firestore is imported lazily inside db(). The presets, get_config() and
# validate_config() are pure functions with no cloud dependency, and a config
# template or a validation check should not require credentials to run -- nor
# should testing them require stubbing a Google module.

COLLECTION = "clients"

# Connection health. Only OK runs; everything else is skipped with a reason, so
# a dead credential shows up as a named state rather than a 403 in the logs.
OK = "ok"
NEEDS_RECONNECT = "needs_reconnect"
NEVER_CONNECTED = "never_connected"
REVOKED = "revoked"

_db = None


class ProjectNotSet(RuntimeError):
    """GCP_PROJECT is empty, so no Firestore call can name its project."""


def db() -> "firestore.Client":  # noqa: F821
    global _db
    if _db is None:
        # Round 98. config.GCP_PROJECT is read from the environment AT IMPORT
        # and defaults to empty. Cloud Run sets it; a terminal does not. With
        # it empty, firestore.Client(project="") builds fine and every call
        # fails deep inside gRPC with RESOURCE_PROJECT_INVALID and forty
        # lines of traceback that never name the missing variable.
        #
        # This has now cost three separate scripts. seed_sample_clients.py
        # hit it in round 92 and the fix was pasted into that one file;
        # report_config.py hit the identical error in round 97 because the
        # fix lived in a script instead of at the door every script comes
        # through. So it is at the door now: one sentence naming the
        # variable and the command, raised before Google is ever called.
        if not str(config.GCP_PROJECT or "").strip():
            raise ProjectNotSet(
                "GCP_PROJECT is not set, so this cannot say which project to "
                "read. Cloud Run sets it; a terminal does not. Run the command "
                "again with GCP_PROJECT=septembers-ops in front of it, or pass "
                "the script's --project flag if it has one.")
        from google.cloud import firestore
        _db = firestore.Client(project=config.GCP_PROJECT)
    return _db


def _now() -> str:
    return dt.datetime.utcnow().isoformat() + "Z"


# --- reading ----------------------------------------------------------------

def meta_default_action(doc: dict | None) -> str:
    """Round 417 (decisions Oct 18 2026 section 6; survey round 4): the Meta
    result a client counts when no one chose one. A client whose measurement
    mode is Leads counts Meta's lead family ("lead", the first of the lead
    keys src/transform.py reads); every other client, including one that never
    chose a mode, keeps omni_purchase exactly as before. A chosen result
    always wins over this default."""
    mode = str((doc or {}).get("measurement_mode") or "").strip()
    return "lead" if mode == "leads" else "omni_purchase"


def _tiktok_org(doc: dict) -> str:
    """Round 535: the agency whose TikTok sign in reads this client, only when
    the tiktok block names the client's own agency (never "default")."""
    block = doc.get("tiktok") if isinstance(doc, dict) else None
    if not isinstance(block, dict):
        return ""
    org = str(block.get("org_id") or "").strip()
    return org if org and org == str(doc.get("org_id") or "").strip() and org not in ("default", "__agency__") else ""


def _block(doc: dict, key: str) -> dict:
    """Audit SRC05-7: one block of a client document, or {} when what is stored
    there is not a record, so one malformed document never stops the flatten
    of every client."""
    v = doc.get(key)
    return v if isinstance(v, dict) else {}


def _flatten(doc: dict) -> dict:
    """Nested document -> the flat dict shape the pipeline already expects.

    Keeps every downstream module unchanged. The nesting is for humans and for
    the portal; the pipeline keeps its existing contract.
    """
    ga4 = _block(doc, "ga4")
    gads = _block(doc, "gads")
    meta = _block(doc, "meta")
    msads = doc.get("msads", {}) or {}
    msads = msads if isinstance(msads, dict) else {}
    alerts = _block(doc, "alerts")
    write = doc.get("write", {}) or {}
    write = write if isinstance(write, dict) else {}   # review R242-2
    crm = _block(doc, "crm")
    shopify = _block(doc, "shopify")
    b = lambda v: "true" if v else ""   # noqa: E731 - pipeline reads truthy strings
    return {
        "client_slug": doc.get("slug", ""),
        "client_name": doc.get("name", ""),
        "active": b(doc.get("active")),
        # Additive, like the status fields below: when the client was added
        # and when each platform was connected, plus the credential each
        # connection actually uses. The agency index needs to find a client
        # among many by when it arrived and by which login reads it; the
        # pipeline ignores keys it does not read.
        "created_at": str(_block(doc, "created").get("at") or ""),
        "created_by": str(_block(doc, "created").get("by") or ""),
        "updated_at": str(doc.get("updated_at") or ""),
        "ga4_connected_at": str(ga4.get("connected_at") or ""),
        # Round 23: the Shopify store, connected from the portal. The shop
        # domain is the connection; the token lives in Secret Manager.
        "shopify_shop": str(shopify.get("shop") or ""),
        "shopify_connected_at": str(shopify.get("connected_at") or ""),
        # Round 124: a store that refused the token, beside the connection.
        "shopify_auth_failed_at": shopify.get("auth_failed_at") or "",
        "shopify_auth_note": shopify.get("auth_note") or "",
        "shopify_auth_failed_since": shopify.get("auth_failed_since") or "",
        "ga4_secret_ref": str(ga4.get("secret_ref") or ""),
        "ga4_connected_email": str(ga4.get("connected_email") or ""),
        "gads_connected_at": str(gads.get("connected_at") or ""),
        "gads_secret_ref": str(gads.get("secret_ref") or ""),
        "gads_connected_email": str(gads.get("connected_email") or ""),
        "meta_connected_at": str(meta.get("connected_at") or ""),
        "meta_secret_ref": str(meta.get("secret_ref") or ""),
        "meta_connected_email": str(meta.get("connected_email") or ""),
        "tz": doc.get("tz") or doc.get("timezone") or "America/Los_Angeles",
        "reporting": doc.get("reporting") or {},
        "report_config": doc.get("report_config") or {},
        "meta_currency": meta.get("currency") or meta.get("account_currency") or "",
        "gads_currency": gads.get("currency") or gads.get("customer_currency_code") or gads.get("account_currency") or "",
        # Round 113: the GA4 property's reporting currency (Admin API), so
        # revenue keeps its own unit.
        "ga4_currency": ga4.get("currency") or "",

        "ga4_enabled": b(ga4.get("enabled")),
        "ga4_property_id": str(ga4.get("property_id") or ""),
        "ga4_mode": ga4.get("mode") or "service_account",
        # status fields are ADDITIVE to the sheet's contract: the pipeline
        # ignores keys it does not read, and this is the health signal the
        # whole store exists to carry. Dropping it in the flatten would mean
        # the cutover silently discards the one thing Firestore knows that the
        # sheet never did.
        "ga4_status": ga4.get("status") or "",
        # Round 120: a sign in that stopped working, beside the connection,
        # never in place of it (mark_auth).
        "ga4_auth_failed_at": ga4.get("auth_failed_at") or "",
        "ga4_auth_note": ga4.get("auth_note") or "",
        "ga4_auth_failed_since": ga4.get("auth_failed_since") or "",

        # Tag Manager, read only: the account and container ids the
        # service account was given Read on. Optional; nothing degrades
        # without it, the funnel just keeps inferred confidence.
        "gtm_account_id": str(_block(doc, "gtm").get("account_id") or ""),
        "gtm_container_id": str(_block(doc, "gtm").get("container_id") or ""),
        "gtm_public_id": str(_block(doc, "gtm").get("public_id") or ""),
        "gtm_status": _block(doc, "gtm").get("status") or "",
        # Round 587: when the current Tag Manager failure began (empty when
        # the last read worked), so a spell is alerted once and answered.
        "gtm_failed_since": str(_block(doc, "gtm").get("failed_since") or ""),
        # Round 592 (Codex C587-1): the spells whose "works again" has not been
        # delivered yet (space separated), so a healthy read offers them again.
        "gtm_recovery_of": str(_block(doc, "gtm").get("recovery_of") or ""),

        "gads_enabled": b(gads.get("enabled")),
        "gads_customer_id": str(gads.get("customer_id") or ""),
        "gads_login_customer_id": str(gads.get("login_customer_id") or ""),
        # Round 127: the manager a client mode sign in reaches the account
        # through (empty: direct). Its own field, so an old MCC mode
        # login_customer_id is never sent with a client's own sign in.
        "gads_client_login_id": str(gads.get("client_login_customer_id") or ""),
        # 2026-09-10: empty stays empty. Inventing "mcc" here meant auth could
        # not tell a configured manager connection from a record that said
        # nothing, and a record that says nothing must refuse, not impersonate.
        "gads_mode": gads.get("mode") or "",
        "gads_status": gads.get("status") or "",
        "gads_auth_failed_at": gads.get("auth_failed_at") or "",
        "gads_auth_note": gads.get("auth_note") or "",
        "gads_auth_failed_since": gads.get("auth_failed_since") or "",

        # Round 130: several accounts per client and campaign level reads
        # (src/accounts.py). The primary keeps its scalar keys above; these
        # say which campaigns of it are read (empty: all of it) and which
        # other accounts are read beside it. Empty when the record has none,
        # so every existing client flattens as it did. Round 131: a stored
        # scope or accounts value that cannot be read never raises here (this
        # flattens every client of the run) and is never read as empty (the
        # whole account): it is carried as the poison marker, which every
        # read, write and hold refuses (src/accounts.py).
        "gads_campaign_ids": accounts.carried_scope(gads.get("campaign_ids")),
        "gads_accounts": accounts.flat_accounts(gads, "gads"),

        # Round 149: Microsoft Ads, mirroring gads key for key where a Google
        # key has a Microsoft meaning. account_id is the numeric AccountId
        # every call uses, account_number the Number Microsoft shows,
        # customer_id the customer that owns the account, and
        # manager_customer_id the manager the sign in goes through (empty:
        # direct), the role gads_client_login_id plays. identity_provider says
        # whose sign in the stored refresh token is: "microsoft" or "google".
        "msads_enabled": b(msads.get("enabled")),
        "msads_account_id": str(msads.get("account_id") or ""),
        "msads_account_number": str(msads.get("account_number") or ""),
        "msads_customer_id": str(msads.get("customer_id") or ""),
        "msads_manager_customer_id": str(msads.get("manager_customer_id") or ""),
        "msads_identity_provider": str(msads.get("identity_provider") or ""),
        "msads_mode": msads.get("mode") or "",
        "msads_status": msads.get("status") or "",
        "msads_auth_failed_at": msads.get("auth_failed_at") or "",
        "msads_auth_note": msads.get("auth_note") or "",
        "msads_auth_failed_since": msads.get("auth_failed_since") or "",
        "msads_secret_ref": str(msads.get("secret_ref") or ""),
        "msads_connected_at": str(msads.get("connected_at") or ""),
        "msads_connected_email": str(msads.get("connected_email") or ""),
        "msads_name": str(msads.get("name") or ""),
        "msads_currency": msads.get("currency") or "",
        "msads_time_zone": str(msads.get("time_zone") or ""),
        "msads_campaign_ids": accounts.carried_scope(msads.get("campaign_ids")),
        "msads_accounts": accounts.flat_accounts(msads, "msads"),
        "msads_monthly_budget": msads.get("monthly_budget") or 0,

        "meta_enabled": b(meta.get("enabled")),
        "meta_ad_account_id": str(meta.get("ad_account_id") or ""),
        "meta_campaign_ids": accounts.carried_scope(meta.get("campaign_ids")),
        "meta_accounts": accounts.flat_accounts(meta, "meta"),
        # Round 417 (section 8 round 4, lead default): a Leads client that never
        # chose a Meta result counts leads, not purchases (meta_default_action).
        "meta_primary_action": meta.get("primary_action") or meta_default_action(doc),
        # Round 135: whether a person chose the Meta result, or it is the
        # default. A chosen platform result may differ from the business
        # goal on purpose (Jefe: a platform goal is not the business goal).
        "meta_primary_action_set": bool(str(meta.get("primary_action") or "").strip()),
        "meta_mode": meta.get("mode") or "",
        "meta_status": meta.get("status") or "",
        "meta_auth_failed_at": meta.get("auth_failed_at") or "",
        "meta_auth_note": meta.get("auth_note") or "",
        "meta_auth_failed_since": meta.get("auth_failed_since") or "",
        # Round 588: when the client's own Meta token ends, and the secret it
        # belongs to (read only while the client still reads that secret).
        "meta_token_expires_ref": str(_block(meta, "token_expires").get("ref") or ""),
        "meta_token_expires_at": str(_block(meta, "token_expires").get("at") or ""),

        # GATE 1. The LABEL is the pin: what this client's CRM count actually
        # means ("verified qualified signups", not "purchases"). The presence
        # of rows is never inferred from config -- the join asks the table.
        "crm_label": crm.get("label") or "",
        "crm_source": crm.get("source") or "",
        "crm_won_label": crm.get("won_label") or "",

        # Sign-in routing + budgets: additive, ignored by the pipeline.
        "portal_emails": [str(e).strip().lower()
                          for e in (doc.get("portal_emails") or []) if e],
        # Round 120: each client sign in's role on this client (access.py).
        # A login with no entry reads as manager, what it could do before.
        "portal_access": {str(k).strip().lower(): dict(v)
                          for k, v in _block(doc, "portal_access").items() if isinstance(v, dict)},
        "org_id": doc.get("org_id") or "",
        # Round 520 (CallRail round A): the client's CallRail company, picked
        # from the agency key's own list. The key is the agency's, never here.
        "callrail_enabled": b(isinstance(doc.get("callrail"), dict) and doc["callrail"].get("enabled") is True),
        "callrail_company_id": str((doc.get("callrail") or {}).get("company_id") or "")
        if isinstance(doc.get("callrail"), dict) else "",
        "callrail_status": str((doc.get("callrail") or {}).get("status") or "")
        if isinstance(doc.get("callrail"), dict) else "",
        "callrail_account_id": str((doc.get("callrail") or {}).get("account_id") or "")
        if isinstance(doc.get("callrail"), dict) else "",
        "callrail_org_id": str((doc.get("callrail") or {}).get("org_id") or "")
        if isinstance(doc.get("callrail"), dict) else "",
        # Round 533 (CallRail round B): which count a client's calls come
        # from. Only the two values; anything else reads as the platform.
        "callrail_call_source": "callrail" if isinstance(doc.get("callrail"), dict)
        and doc["callrail"].get("call_source") == "callrail" else "platform",
        # Round 535 (TikTok round B): the client's advertiser, picked from its
        # agency's sign in list (portal /c/<slug>/tiktok). The agency mode and
        # org are set only when the block's org is the client's own agency, so
        # tiktok_api.resolve_identity reads that agency's sign in and never the
        # house agency's (review R452-15); otherwise it refuses by name.
        "tiktok_enabled": b(isinstance(doc.get("tiktok"), dict) and doc["tiktok"].get("enabled") is True
                            and str(doc["tiktok"].get("advertiser_id") or "").strip()),
        "tiktok_advertiser_id": str((doc.get("tiktok") or {}).get("advertiser_id") or "").strip()
        if isinstance(doc.get("tiktok"), dict) else "",
        "tiktok_mode": "agency" if _tiktok_org(doc) else "",
        "tiktok_agency_org": _tiktok_org(doc),
        "vertical": doc.get("vertical") or "",   # round 392: decision 4 round A1
        "measurement_mode": doc.get("measurement_mode") or "",   # round 410: section 8 round 1
        # Round 597 (report opens, round A): when a report was last opened, for
        # the agency's Clients table. Additive; the pipeline does not read it.
        "opens": dict(doc["opens"]) if isinstance(doc.get("opens"), dict) else {},
        "leads_hide_revenue": doc.get("leads_hide_revenue") is True,   # round 413: decision 6
        "meta_monthly_budget": meta.get("monthly_budget") or 0,
        "gads_monthly_budget": gads.get("monthly_budget") or 0,

        # Round 119: blank stays blank, so notify.resolve falls through to the
        # agency channels (docs/ALERTS.md, "A blank channel falls through to
        # the agency default"). Writing "in_platform" here silenced every
        # Firestore client, so no pipeline alert ever reached anyone.
        "alert_channel": alerts.get("channel") or "",
        "alert_target": alerts.get("target") or "",
        "write_enabled": b(write.get("enabled")),
        # Round 242 (M2f): the Microsoft write opt in, separate from Google's
        # (guards: a Google opt in never passes a Microsoft write). It lives
        # at write.msads_enabled and is off unless set; turning it on is
        # Jefe's call, per client.
        # Strict: only a true value turns it on, so "false" or "no" stays off.
        "msads_write_enabled": "true" if str(write.get("msads_enabled") or ""
                                            ).strip().lower() in ("true", "yes", "y", "1") else "",
        "write_budget_ceiling_micros": str(write.get("budget_ceiling_micros") or ""),
        "looker_url": doc.get("looker_url") or "",
        # Round 93: the demo flag. Round 91 put a "Sample data" banner on
        # every page of a sample workspace and took it out of the meter, and
        # the banner never appeared once in production, because this flatten
        # is a WHITELIST and nobody added the key to it. The meter reads the
        # raw document through list_all() so billing was right; the portal
        # reads this, so the label was silently dropped on the way through.
        # A flag that governs whether a made up number is labelled as made
        # up is not an optional key.
        # Review TR497-1 (round 497): strict. Real pulls skip a sample
        # workspace, so a stray "false" must never read as true.
        "sample": "true" if doc.get("sample") in (True, "true", "True") else "",
    }


def load_clients(include_inactive: bool = False) -> list[dict]:
    """Every active client, flattened. Drop in replacement for registry.load_clients."""
    out = []
    for snap in db().collection(COLLECTION).stream():
        doc = snap.to_dict() or {}
        doc.setdefault("slug", snap.id)
        if include_inactive or doc.get("active"):
            out.append(_flatten(doc))
    return out


def get(slug: str) -> dict | None:
    """The full nested document. For the portal, which needs connection state."""
    snap = db().collection(COLLECTION).document(slug).get()
    if not snap.exists:
        return None
    doc = snap.to_dict() or {}
    doc.setdefault("slug", snap.id)
    return doc


def list_all() -> list[dict]:
    out = []
    for snap in db().collection(COLLECTION).stream():
        doc = snap.to_dict() or {}
        doc.setdefault("slug", snap.id)
        out.append(doc)
    return sorted(out, key=lambda d: d.get("name") or d.get("slug", ""))


# --- writing ----------------------------------------------------------------

def gtm_version_summary(body: dict, seen_at: str) -> dict:
    """Round 111: the parts of a live Tag Manager version a change log needs,
    small enough to keep one document per publish. Tags keep their id, name,
    type, paused flag, firing triggers and fingerprint so the next version can
    be diffed tag by tag."""
    tags = []
    for t in (body.get("tag") or [])[:400]:
        tags.append({"tagId": str(t.get("tagId") or ""), "name": str(t.get("name") or "")[:120],
                     "type": str(t.get("type") or ""), "paused": bool(t.get("paused")),
                     "firing": ",".join(sorted(str(x) for x in (t.get("firingTriggerId") or []))),
                     "fingerprint": str(t.get("fingerprint") or "")})
    return {"version_id": str(body.get("containerVersionId") or ""),
            "name": str(body.get("name") or "")[:160],
            "fingerprint": str(body.get("fingerprint") or ""),
            "first_seen": seen_at, "tags": tags,
            "trigger_count": len(body.get("trigger") or []),
            "variable_count": len(body.get("variable") or [])}


def record_gtm_version(slug: str, body: dict, seen_at: str) -> bool:
    """Keep each live version the first time it is seen (round 111). Returns
    True when this sync saw a version the history did not have: a publish."""
    summary = gtm_version_summary(body, seen_at)
    if not summary["version_id"]:
        return False
    ref = (db().collection(COLLECTION).document(slug)
           .collection("gtm_versions").document(summary["version_id"]))
    if ref.get().exists:
        return False
    ref.set(summary)
    return True


# Round 588: a Meta sign in (about 60 days, no refresh) is told this many days
# before it ends. One number for the run (src/main.py) and the portal's tick.
META_EXPIRY_WARN_DAYS = 7


def upsert(slug: str, data: dict) -> None:
    """Merge fields into a client document. Never clobbers untouched keys."""
    data = dict(data)
    data["slug"] = slug
    data["updated_at"] = _now()
    db().collection(COLLECTION).document(slug).set(data, merge=True)


def already_exists(exc: Exception) -> bool:
    """Firestore refused a create because the document is already there.
    Matched by name as well as by type so the check holds when the client
    library is not importable, which is the case in the test tree."""
    if type(exc).__name__ == "AlreadyExists":
        return True
    return "already exists" in str(exc).lower()


def create(slug: str, data: dict) -> bool:
    """Create a client document, or answer False because the id is taken.

    2026-09-09. Asking whether a slug is free and then writing it is two
    round trips with a gap in the middle, and two submissions landing in that
    gap agree on the same free id. The second one then merges over the first
    and one of the two operators has a client they did not create. A create
    only write cannot do that: the store decides, not the caller."""
    data = dict(data)
    data["slug"] = slug
    data["updated_at"] = _now()
    ref = db().collection(COLLECTION).document(slug)
    try:
        ref.create(data)
    except Exception as exc:  # noqa: BLE001 - a taken id is an answer, not a fault
        if already_exists(exc):
            return False
        raise
    return True


PREFS = "prefs"


# Workspace chrome may request preferences several times in one response.
# Cache only that actor's preferences, never client records or auth decisions.
_PREFS_CACHE: OrderedDict = OrderedDict()
_PREFS_LOCK = threading.RLock()
_PREFS_TTL = 20.0
_PREFS_LIMIT = 256
_PREFS_GENERATION = 0


def get_prefs(actor: str) -> dict:
    """Bounded, copy-safe short-lived read of an actor's workspace preferences.

    Failures propagate; they are not cached as empty successful reads. The
    store call has a finite deadline so unavailable preferences cannot hang
    continuous navigation for the client's default RPC timeout.
    """
    key = (actor or "").strip().lower()
    if not key:
        return {}
    with _PREFS_LOCK:
        hit = _PREFS_CACHE.get(key)
        if hit and hit[0] > time.monotonic():
            _PREFS_CACHE.move_to_end(key)
            return copy.deepcopy(hit[1])
        _PREFS_CACHE.pop(key, None)
        generation = _PREFS_GENERATION
    snap = db().collection(PREFS).document(key).get(timeout=2.0, retry=None)
    value = (snap.to_dict() or {}) if snap.exists else {}
    with _PREFS_LOCK:
        if generation == _PREFS_GENERATION:
            _PREFS_CACHE[key] = (time.monotonic() + _PREFS_TTL, copy.deepcopy(value))
            while len(_PREFS_CACHE) > _PREFS_LIMIT:
                _PREFS_CACHE.popitem(last=False)
    return copy.deepcopy(value)


def set_prefs(actor: str, data: dict) -> None:
    """Merge preferences; evict only after a confirmed write succeeds."""
    global _PREFS_GENERATION
    key = (actor or "").strip().lower()
    if not key:
        return
    data = dict(data)
    data["updated_at"] = _now()
    with _PREFS_LOCK:
        db().collection(PREFS).document(key).set(data, merge=True, timeout=2.0, retry=None)
        _PREFS_GENERATION += 1  # An older in-flight read must not repopulate stale cache.
        _PREFS_CACHE.pop(key, None)


def set_rail_fold(actor: str, folded: bool, seen) -> dict:
    """Round 142 (Jefe): whether a person keeps the workspace rail folded.
    Only this one field is written (a merge never touches rail_order or
    pins), under a version check: `seen` is the version the page was drawn
    with, and a newer one written from another tab wins and is returned.
    {"saved": bool, "folded": bool, "v": int}."""
    global _PREFS_GENERATION
    key = (actor or "").strip().lower()
    if not key:
        return {"saved": False, "folded": bool(folded), "v": 0}
    ref = db().collection(PREFS).document(key)
    for _ in range(4):
        snap = ref.get(timeout=2.0, retry=None)
        held = ((snap.to_dict() or {}) if snap.exists else {}).get("rail_fold") or {}
        v = int(held.get("v") or 0)
        if seen is not None and int(seen) != v:
            return {"saved": False, "folded": bool(held.get("folded")), "v": v}
        body = {"rail_fold": {"folded": bool(folded), "v": v + 1, "at": _now()}}
        try:
            if snap.exists:
                ref.update(body, option=db().write_option(last_update_time=snap.update_time), timeout=2.0, retry=None)
            else:
                ref.create(body, timeout=2.0, retry=None)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ in ("AlreadyExists", "Conflict", "FailedPrecondition", "Aborted"):
                continue
            raise
        with _PREFS_LOCK:
            _PREFS_GENERATION += 1
            _PREFS_CACHE.pop(key, None)
        return {"saved": True, "folded": bool(folded), "v": v + 1}
    raise RuntimeError("The preference kept changing.")


# Round 149: the fields a Microsoft Ads connection records beside its
# account (the account's own facts and how it is reached). Anything else
# passed in `details` is refused, so a caller cannot slip a credential in.
MSADS_DETAILS = ("account_number", "customer_id", "manager_customer_id", "name", "currency", "time_zone",
                 "identity_provider")
IDENTITY_PROVIDERS = ("microsoft", "google")


def set_connection(slug: str, platform: str, *, mode: str, secret_ref: str | None,
                   account_id: str | None = None, connected_email: str | None = None,
                   status: str = OK, expires_at: str | None = None,
                   note: str = "", expected_connection_owner: str = "",
                   login_customer_id: str | None = None, details: dict | None = None) -> None:
    """Record a completed OAuth connection.

    Round 127: a Google Ads connection in client mode says how its sign in
    reaches the account: `client_login_customer_id` is the manager account it
    goes through (an agency connecting a client under its own manager from
    the connections page), or empty for direct access. It is written on every
    client mode Google Ads connection, so a later direct reconnect clears a
    manager an earlier one recorded.

    Round 149: a Microsoft Ads connection (platform "msads") writes the same
    fields, its account under `account_id`, and in `details` the account's
    number, customer, manager customer (empty for direct access), name,
    currency, time zone and identity_provider ("microsoft" or "google"). The
    manager customer is written on every msads connection, so a later direct
    reconnect clears a manager an earlier one recorded, as on Google Ads.

    `secret_ref` is a NAME, never a token. If a caller ever passes something that
    looks like a credential, that is a bug worth failing loudly on rather than
    silently persisting, so it is checked here.
    """
    if secret_ref and len(secret_ref) > 120:
        raise ValueError(
            "secret_ref looks like a credential, not a secret name. "
            "Tokens go in Secret Manager; this database stores only the pointer."
        )

    conn = {
        "mode": mode,
        "secret_ref": secret_ref,
        "status": status,
        "connected_at": _now(),
        "last_verified": _now(),
        "note": note,
    }
    if account_id is not None:
        key = {"ga4": "property_id", "gads": "customer_id", "meta": "ad_account_id", "msads": "account_id"}[platform]
        conn[key] = str(account_id)
        conn["enabled"] = True
    if connected_email:
        conn["connected_email"] = connected_email
    if platform == "gads" and mode == "client":
        conn["client_login_customer_id"] = re.sub(r"[^0-9]", "", str(login_customer_id or ""))
    if platform == "msads":
        d = dict(details or {})
        extra = [k for k in d if k not in MSADS_DETAILS]
        if extra:
            raise ValueError(f"set_connection(msads) does not record {', '.join(sorted(extra))}")
        provider = str(d.get("identity_provider") or "microsoft").strip().lower()
        if provider not in IDENTITY_PROVIDERS:
            raise ValueError("identity_provider is microsoft or google")
        for k in ("customer_id", "manager_customer_id"):
            conn[k] = re.sub(r"[^0-9]", "", str(d.get(k) or ""))
        for k in ("account_number", "name", "currency", "time_zone"):
            if d.get(k) is not None:
                conn[k] = str(d.get(k) or "")[:200]
        conn["identity_provider"] = provider
    elif details:
        raise ValueError("details are recorded for Microsoft Ads connections only")
    if expires_at:
        conn["expires_at"] = expires_at

    ref = db().collection(COLLECTION).document(slug)
    if expected_connection_owner:
        # This path is used by the portal's resumable connections picker.
        import atomic_store
        def activate(current):
            if not current or current.get("connection_owner") != expected_connection_owner:
                raise RuntimeError("A newer connection attempt owns this client")
            return {**current, "slug": slug, platform: {**(current.get(platform) or {}), **conn},
                    "updated_at": _now()}, None
        atomic_store.change(ref, activate)
    else:
        ref.set({"slug": slug, platform: conn, "updated_at": _now()}, merge=True)


def collector_quiet_paths(slug: str) -> list[str] | None:
    """Round 119. The pages where our tag only counts the pageview, from the
    client's collector key (collection client_keys, issued by
    scripts/crm_client_key.py): the union of every key's quiet_paths. The
    tag adds its own defaults (checkout, order confirmation) on top. None
    when the keys could not be read, which is not the same as no quiet pages."""
    try:
        from google.cloud.firestore_v1 import FieldFilter
        docs = list(db().collection("client_keys")
                    .where(filter=FieldFilter("client_slug", "==", slug)).stream())
    except Exception:  # noqa: BLE001 - unread is unknown, never "none"
        return None
    out: list[str] = []
    for d in docs:
        for q in (d.to_dict() or {}).get("quiet_paths") or []:
            q = str(q).strip()
            if q and q not in out:
                out.append(q)
    return out


def add_quiet_paths(slug: str, paths: list[str]) -> int:
    """Round 119. Add pages to every collector key of this client, so our tag
    stops capturing there within the config cache (five minutes). Returns the
    number of keys updated; 0 means the client has no key."""
    from google.cloud.firestore_v1 import FieldFilter
    clean = []
    for q in paths:
        q = " ".join(str(q).split())[:120]
        if q and q not in clean:
            clean.append(q)
    if not clean:
        return 0
    keys = db().collection("client_keys")
    n = 0
    for d in keys.where(filter=FieldFilter("client_slug", "==", slug)).stream():
        have = [str(x) for x in (d.to_dict() or {}).get("quiet_paths") or []]
        keys.document(d.id).update({"quiet_paths": (have + [q for q in clean if q not in have])[:20]})
        n += 1
    return n


def mark_health(slug: str, platform: str, status: str, note: str = "") -> None:
    """Called by the token health check. Separated from set_connection so a
    routine verification never overwrites who connected it or when."""
    db().collection(COLLECTION).document(slug).set({
        platform: {"status": status, "last_verified": _now(), "health_note": note[:500]},
        "updated_at": _now(),
    }, merge=True)


def mark_auth(slug: str, platform: str, note: str = "", since: str = "") -> None:
    """Round 120 (circles audit, loop closer 2): the platform's sign in
    failed (a note) or works again (""). Kept apart from status on purpose:
    a failed sign in does not unmake the connection or hide what it already
    read, so every screen keeps the history and shows the failure beside
    it.

    Round 123: `since` is when this failure began, written once, at the
    first failure (auth_failed_at moves on every failing run); it names the
    failure's alert in the outbox, so a destination that missed it is tried
    again on the next run and nobody gets it twice. Cleared with the
    failure."""
    body = {"auth_failed_at": _now() if note else "", "auth_note": str(note or "")[:500]}
    if not note:
        body["auth_failed_since"] = ""
    elif since:
        body["auth_failed_since"] = str(since)
    db().collection(COLLECTION).document(slug).set({
        platform: body,
        "updated_at": _now(),
    }, merge=True)


def callrail_org(oid: str) -> dict:
    """Round 520: an agency's CallRail connection block (orgs/<oid>.callrail):
    account id, the secret's name, status. Never the key itself."""
    if not oid:
        return {}
    snap = db().collection("orgs").document(oid).get()
    block = (snap.to_dict() or {}).get("callrail") if snap.exists else None
    return dict(block) if isinstance(block, dict) else {}


def _org_mark(oid: str, platform: str, note: str) -> str:
    """Round 666: mark an agency's CallRail or TikTok block failed (a note)
    or working (""). A failure that continues keeps the time it began, so
    the spell has one stable id and the agency is told once per spell.
    Returns that time ("" when marked working or not written)."""
    if not oid:
        return ""
    now = _now()
    began = ""
    if note:
        try:
            snap = db().collection("orgs").document(oid).get()
            old = (snap.to_dict() or {}).get(platform) if snap.exists else None
            old = old if isinstance(old, dict) else {}
            if str(old.get("status") or "") == "failed":
                began = str(old.get("failed_at") or "")
        except Exception:  # noqa: BLE001 - unread: a new spell, told once more at worst
            began = ""
        began = began or now
    body = {"status": "failed" if note else "ok", "note": str(note or "")[:300],
            "failed_at": began, "checked_at": now}
    db().collection("orgs").document(oid).set({platform: body}, merge=True)
    return began


def set_org_owed(oid: str, platform: str, spells: list) -> None:
    """Round 666: the failure spells of an agency's CallRail or TikTok
    connection whose "works again" answer is still owed (an empty list when
    none). Merged beside the status fields."""
    if not oid:
        return
    db().collection("orgs").document(oid).set(
        {platform: {"recovery_of": [str(x) for x in (spells or []) if x][-20:]}}, merge=True)


def mark_callrail_org(oid: str, note: str = "") -> str:
    """Round 520: the agency's CallRail key failed (a note) or works again
    (""). Written beside the connection, so its settings page says so.
    Round 666: returns when the failure began (see _org_mark)."""
    return _org_mark(oid, "callrail", note)


def tiktok_org(oid: str) -> dict:
    """Round 536: an agency's TikTok sign in block (orgs/<oid>.tiktok): the
    secret's name, status and the advertisers listed. Never the token."""
    if not oid:
        return {}
    snap = db().collection("orgs").document(oid).get()
    block = (snap.to_dict() or {}).get("tiktok") if snap.exists else None
    return dict(block) if isinstance(block, dict) else {}


def mark_tiktok_org(oid: str, note: str = "") -> str:
    """Round 536: the agency's TikTok sign in was refused (a note) or works
    again (""). Only the status fields are merged, so the advertiser list
    and the secret's name stay as the sign in saved them.
    Round 666: returns when the failure began (see _org_mark)."""
    return _org_mark(oid, "tiktok", note)


def needs_attention() -> list[dict]:
    """Every connection that will fail or has failed. Drives the portal banner
    and the daily alert, so a dead credential is noticed before a client notices."""
    out = []
    for doc in list_all():
        for platform in ("ga4", "gads", "meta", "msads"):
            c = doc.get(platform) or {}
            if not c.get("enabled"):
                continue
            if c.get("status") in (NEEDS_RECONNECT, REVOKED):
                out.append({"slug": doc["slug"], "name": doc.get("name", ""),
                            "platform": platform, "status": c["status"],
                            "note": c.get("health_note", "")})
            elif c.get("auth_failed_at"):
                out.append({"slug": doc["slug"], "name": doc.get("name", ""),
                            "platform": platform, "status": NEEDS_RECONNECT,
                            "note": c.get("auth_note", "")})
            if platform == "msads" and isinstance(c.get("accounts"), list):
                # Review TR-152B-2: an account read beside the main one keeps
                # its own sign in state; a failed one needs attention too.
                for x in c["accounts"]:
                    if isinstance(x, dict) and x.get("auth_failed_at"):
                        out.append({"slug": doc["slug"], "name": doc.get("name", ""),
                                    "platform": platform, "status": NEEDS_RECONNECT,
                                    "account_id": str(x.get("account_id") or ""),
                                    "note": f"account {x.get('account_id')}: {x.get('auth_note', '')}"})
    return out


# --- migration --------------------------------------------------------------

def migrate_from_sheet(rows: list[dict]) -> int:
    """Import from the registry sheet. Idempotent: re-running updates rather
    than duplicating, because slug is the document id.

    A platform section a client has CONNECTED through the portal (status ok)
    is left alone except for `enabled`. The reasoning cuts both ways:

      * On first import, a sheet row saying mode=client is a statement of
        intent, not proof a token exists -- so unconnected platforms import as
        NEVER_CONNECTED until a health check or a portal connect proves
        otherwise. Optimism here is what produces a 403 at 5am.

      * After a portal connect, the ROLES REVERSE. The Firestore identity was
        chosen by the client from a list their own login could actually see;
        the sheet cell was typed by hand. Letting the sheet overwrite it would
        silently undo a real connection -- status back to never_connected,
        property id back to whatever the cell says -- and the pipeline would
        quietly pull the wrong property while the portal still shows
        "connected". Re-running an import must never regress a connection.

    `enabled` still comes from the sheet in all cases: enablement is the
    agency's decision and the sheet is where it lives until the cutover.
    """
    t = lambda v: str(v or "").strip().lower() in {"true", "yes", "y", "1"}  # noqa: E731
    n = 0
    for r in rows:
        slug = str(r.get("client_slug") or "").strip()
        if not slug:
            continue
        existing = get(slug) or {}

        def _platform(name: str, fresh: dict) -> dict:
            already = existing.get(name) or {}
            if already.get("status") == OK:
                # Connected through the portal: the sheet may update only
                # enablement. Identity, mode, secret_ref and status stand.
                return {"enabled": fresh["enabled"]}
            return fresh

        upsert(slug, {
            "name": r.get("client_name") or slug,
            "active": t(r.get("active")),
            "ga4": _platform("ga4", {
                "enabled": t(r.get("ga4_enabled")),
                "property_id": str(r.get("ga4_property_id") or "").strip(),
                "mode": (str(r.get("ga4_mode") or "service_account").strip().lower()
                         or "service_account"),
                "status": NEVER_CONNECTED,
            }),
            "gads": _platform("gads", {
                "enabled": t(r.get("gads_enabled")),
                "customer_id": str(r.get("gads_customer_id") or "").strip(),
                "login_customer_id": str(r.get("gads_login_customer_id") or "").strip(),
                "mode": str(r.get("gads_mode") or "").strip().lower(),
                "status": NEVER_CONNECTED,
            }),
            "meta": _platform("meta", {
                "enabled": t(r.get("meta_enabled")),
                "ad_account_id": str(r.get("meta_ad_account_id") or "").strip(),
                # Round 136 (Codex R135 note): a legacy row with no action
                # stores none, so it reads as the default and not as chosen.
                "primary_action": str(r.get("meta_primary_action") or "").strip(),
                "mode": str(r.get("meta_mode") or "").strip().lower(),
                "status": NEVER_CONNECTED,
            }),
            "alerts": {
                "channel": r.get("alert_channel") or "in_platform",
                "target": r.get("alert_target") or "",
            },
            "write": {
                "enabled": t(r.get("write_enabled")),
                "budget_ceiling_micros": str(r.get("write_budget_ceiling_micros") or "").strip(),
                # Review R242-1: a sheet's Microsoft opt in survives the cutover.
                # Only a sheet that has the column sets it, so a rerun never
                # clears an opt in set in the portal store.
                **({"msads_enabled": t(r.get("msads_write_enabled"))} if "msads_write_enabled" in r else {}),
            },
            "looker_url": r.get("looker_url") or "",
            "migrated_at": _now(),
        })
        n += 1
    return n


# ============================================================================
# SECTION A -- the per-client KPI mapping block
# ============================================================================
# From the Native GA4 Client Report spec (v1.0). This is the only part of a
# report definition that changes per client; every section reads its values
# instead of hard-coding a business model.
#
# It lives here rather than in the registry sheet for a structural reason, not
# a stylistic one: funnel_steps and channels_in_scope are ORDERED LISTS OF
# OBJECTS. A spreadsheet cell can hold a JSON blob, but then the sheet stops
# being the human-editable thing it exists to be, and nothing validates it
# until a report renders wrong in front of a client. Firestore already stores
# one nested document per client; this is the shape it was built for.
#
# Without this block a "template" silently assumes one client's funnel and
# breaks on the next account -- it becomes a Example Nonprofit report with the names
# swapped, which is exactly what a template must not be.

BUSINESS_MODELS = ("lead_gen", "ecommerce", "saas")

# What each model defaults to. An override in the client's own config always
# wins; these exist so onboarding a typical account is one field, not twenty.
PRESETS: dict[str, dict] = {
    "lead_gen": {
        "direction": "minimize",          # cost per result
        "value_metric": None,
        "funnel_steps": [
            {"label": "Sessions",         "source": "metric", "ref": "sessions"},
            {"label": "Engaged sessions", "source": "metric", "ref": "engagedSessions"},
            {"label": "Registrations",    "source": "event",  "ref": "complete_registration"},
        ],
    },
    "ecommerce": {
        "direction": "maximize",          # return on ad spend
        "value_metric": "purchaseRevenue",
        "funnel_steps": [
            {"label": "Sessions",         "source": "metric", "ref": "sessions"},
            {"label": "Engaged sessions", "source": "metric", "ref": "engagedSessions"},
            {"label": "Add to cart",      "source": "metric", "ref": "addToCarts"},
            {"label": "Purchases",        "source": "metric", "ref": "ecommercePurchases"},
        ],
    },
    "saas": {
        "direction": "minimize",
        "value_metric": None,
        "funnel_steps": [
            {"label": "Sessions",         "source": "metric", "ref": "sessions"},
            {"label": "Engaged sessions", "source": "metric", "ref": "engagedSessions"},
            {"label": "Sign ups",         "source": "event",  "ref": "sign_up"},
            {"label": "Trial starts",     "source": "event",  "ref": "start_trial"},
        ],
    },
}

DEFAULT_WINDOW = {
    "primary": 7,
    "trailing": 28,
    # GA4 reprocesses recent data for roughly 24-48h and key-event counts
    # backfill. Any window overlapping these days is provisional, and the report
    # says so rather than presenting a number that will move.
    "provisional_days": 2,
}

DEFAULT_SOURCE_OF_TRUTH = {
    # Round 159 (docket T1): auto is the CRM when it has rows, else GA4
    # (Jefe, Oct 7 decision 2). crm | ga4 | pixel pin one; backend is legacy
    # for crm.
    "authoritative": "auto",      # auto | crm | ga4 | pixel | backend
    "backend_owner": "",
    "ga4_role": "live estimate",
    "pixel_role": "directional",
}


def default_config(business_model: str = "lead_gen") -> dict:
    """A complete, valid config for a new client. Never returns a partial."""
    model = business_model if business_model in BUSINESS_MODELS else "lead_gen"
    preset = PRESETS[model]
    return {
        "business_model": model,
        "primary_kpi": {
            "label": "", "ga4_event": "", "goal_cost": None,
            "direction": preset["direction"], "value_metric": preset["value_metric"],
        },
        "funnel_steps": [dict(s) for s in preset["funnel_steps"]],
        "pipeline": default_pipeline(model),
        "channels_in_scope": [],
        "source_of_truth": dict(DEFAULT_SOURCE_OF_TRUTH),
        "report_window": dict(DEFAULT_WINDOW),
    }



# --- the client's own pipeline ----------------------------------------------
# Round 97 (Jefe): "the crm should be dynamic so it does not just rely on
# monetary value if clients do not want to attach that, so like salesforce
# close won, lost, etc."
#
# The product already had nine goal kinds and five of them were money free,
# so "not everything is revenue" was half true. What it had nowhere at all
# was a LOST state. Every kind counted wins, so a nonprofit that converted
# 332 of 1,868 requests could show the 332 and had no way to say what
# happened to the other 1,536, which means no close rate and no reasons --
# the two numbers an operator actually manages against.
#
# A pipeline is an ORDERED LIST OF STAGES the client names themselves, each
# classified as one of three kinds. The kind is what the product reads; the
# label is what the client reads. That split is the whole design: September
# never has to know what "Unresponsive" means to Example Nonprofit or what
# "Procurement" means to a SaaS buyer, and neither client is shown the
# other's vocabulary.
#
#   open  still in play, counted as neither won nor lost
#   won   the outcome the client is paid for, or in a nonprofit's case the
#         one they exist to produce
#   lost  it ended without that outcome, and the stage label is the reason
#
# Money is deliberately absent. A stage may carry a value and most will not.

STAGE_KINDS = ("open", "won", "lost")


def default_pipeline(business_model: str = "lead_gen") -> dict:
    """A usable pipeline for a new client, in that model's own language."""
    presets = {
        "lead_gen": [("enquiry", "Enquiry", "open"), ("qualified", "Qualified", "open"),
                     ("won", "Closed won", "won"), ("unresponsive", "Unresponsive", "lost"),
                     ("not_interested", "Not interested", "lost")],
        "saas": [("trial", "Trial started", "open"), ("demo", "Demo booked", "open"),
                 ("won", "Closed won", "won"), ("lost_competitor", "Lost to competitor", "lost"),
                 ("lost_no_budget", "No budget", "lost"), ("lost_silent", "Went quiet", "lost")],
        "ecommerce": [("cart", "Cart started", "open"), ("purchased", "Purchased", "won"),
                      ("abandoned", "Abandoned", "lost"), ("refunded", "Refunded and returned", "lost")],
    }
    model = business_model if business_model in BUSINESS_MODELS else "lead_gen"
    return {"label": "Pipeline",
            "stages": [{"key": k, "label": lab, "kind": kind}
                       for k, lab, kind in presets[model]]}


def validate_pipeline(pipeline: dict) -> list[str]:
    """Every way a pipeline can be wrong and still render.

    A pipeline with no won stage produces a close rate of zero on an account
    that is closing business, which is worse than no close rate at all.
    """
    problems: list[str] = []
    stages = (pipeline or {}).get("stages")
    if not isinstance(stages, list) or not stages:
        return ["pipeline.stages is empty: there are no outcomes to count"]
    seen = set()
    for st in stages:
        if not isinstance(st, dict):
            problems.append(f"pipeline stage {st!r} is not a stage")
            continue
        key = str(st.get("key") or "").strip()
        if not key:
            problems.append(f"pipeline stage {st.get('label') or st!r}: key is empty")
        elif key in seen:
            problems.append(f"pipeline stage key {key!r} appears twice; a record "
                            f"would be counted in two stages")
        seen.add(key)
        if not str(st.get("label") or "").strip():
            problems.append(f"pipeline stage {key!r}: label is empty, so the "
                            f"client would read a machine key")
        if st.get("kind") not in STAGE_KINDS:
            problems.append(f"pipeline stage {key!r}: kind must be one of "
                            f"{', '.join(STAGE_KINDS)}")
    kinds = {st.get("kind") for st in stages if isinstance(st, dict)}
    if "won" not in kinds:
        problems.append("pipeline has no won stage: every close rate would read "
                        "zero on an account that is closing business")
    return problems


def pipeline_totals(counts: dict, pipeline: dict, conflicted: int = 0) -> dict:
    """Stage counts -> won, lost, open, decided and close rate.

    `counts` is stage key to a number, as the ledger reports it. A stage the
    client defined but has no records in is a ZERO, never an absence: the
    difference between "nobody was marked not interested" and "we cannot see
    that stage" is the difference this whole product is built on.

    The close rate is won over DECIDED, not over everything. Records still
    open have not failed to convert; counting them as failures would make a
    healthy pipeline look broken in its first week and the number would move
    whenever old records aged out rather than when performance changed.
    """
    import math
    problems = validate_pipeline(pipeline)
    if problems:
        raise ValueError('; '.join(problems))
    def count(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or int(value) != value:
            raise ValueError('Pipeline counts must be finite nonnegative integers')
        return int(value)
    counts = {key: count(value) for key, value in counts.items()}
    stages = (pipeline or {}).get("stages") or []
    out = {"stages": [], "won": 0, "lost": 0, "open": 0}
    for st in stages:
        if not isinstance(st, dict) or st.get("kind") not in STAGE_KINDS:
            continue
        n = counts.get(str(st.get("key") or ""), 0)
        n = int(n) if isinstance(n, (int, float)) and n == n else 0
        out["stages"].append({"key": st.get("key"), "label": st.get("label"),
                              "kind": st.get("kind"), "n": n})
        out[st["kind"]] += n
    # Round 99: records carrying two different outcomes on the same date are
    # counted as NEITHER won nor lost. Preferring the win would overstate
    # performance, preferring the loss would understate it, and picking
    # arbitrarily would do both on alternate days -- which is what happened
    # on Example Nonprofit's first import, where four people appeared in both the
    # subscriptions file and the unresponsive file. They are reported on
    # their own so the client can go and fix their records.
    out["conflicted"] = count(conflicted)
    known = {st['key'] for st in stages}
    out['unmapped'] = {key: n for key,n in counts.items() if key not in known and n}
    out['unmapped_total'] = sum(out['unmapped'].values())
    out["decided"] = out["won"] + out["lost"]
    out["total"] = out["decided"] + out["open"] + out["conflicted"] + out['unmapped_total']
    # No decided records is not a zero percent close rate. It is no rate.
    out["close_rate"] = (out["won"] / out["decided"]) if out["decided"] else None
    return out

def get_config(slug: str, doc: dict | None = None) -> dict:
    """The client's resolved report config: preset defaults, client overrides on top.

    Always returns a usable config. A client who has never been configured gets
    the lead_gen defaults with an empty KPI event, and validate_config() is what
    says so -- rendering must never crash on a half configured account, it must
    show what is missing.

    Pass `doc` to avoid a second read when the caller already has the document.
    """
    doc = doc if doc is not None else (get(slug) or {})
    stored = doc.get("report_config") or {}
    cfg = default_config(stored.get("business_model", "lead_gen"))

    for key in ("primary_kpi", "source_of_truth", "report_window"):
        if isinstance(stored.get(key), dict):
            cfg[key].update({k: v for k, v in stored[key].items() if v is not None})
    for key in ("funnel_steps", "channels_in_scope"):
        if stored.get(key):
            # Round 972 (review R972-2): a copy, so the KPI step appended
            # below never lands in the caller's document (a request shares
            # its one client document read between callers).
            cfg[key] = copy.deepcopy(stored[key])
    if 'pipeline' in stored:
        cfg['pipeline'] = copy.deepcopy(stored['pipeline'])
    if stored.get("business_model") in BUSINESS_MODELS:
        cfg["business_model"] = stored["business_model"]

    # Round 423: the client's measurement mode (round 410) travels with the
    # config, because the Meta pages read it from here (dashboard._leads_mode;
    # rounds 414 and 420). It lives on the client record, not in
    # report_config, so it is copied in as stored; "" when never chosen.
    cfg["measurement_mode"] = str(doc.get("measurement_mode") or "").strip()

    # The KPI event is the last funnel step by definition. Appending it here
    # rather than asking whoever fills the config to repeat it removes the
    # single most likely way for the funnel and the headline to disagree.
    event = (cfg["primary_kpi"].get("ga4_event") or "").strip()
    if event and not any(s.get("ref") == event for s in cfg["funnel_steps"]):
        cfg["funnel_steps"].append({
            "label": cfg["primary_kpi"].get("label") or event,
            "source": "event", "ref": event,
        })
    return cfg


def saved_funnels(doc: dict | None) -> list[dict]:
    """The client's saved funnels, normalized: id, name, event steps in
    order, the finish line event, its label and goal cost. The DEFAULT
    funnel is the report config itself (funnel_steps and primary_kpi),
    which every receipt, health check and Meta lens reads; the saved ones
    are views the GA4 tab can switch to. `funnel_default` names which saved
    funnel the config was last written from, so the studio can show it."""
    out = []
    for f in (doc or {}).get("funnels") or []:
        if not isinstance(f, dict) or not f.get("id"):
            continue
        steps = [str(x).strip()[:120] for x in (f.get("steps") or []) if str(x).strip()][:6]
        out.append({"id": str(f["id"])[:40], "name": str(f.get("name") or "")[:80] or "Untitled funnel",
                    "steps": steps, "kpi": str(f.get("kpi") or "").strip()[:120],
                    "kpi_label": str(f.get("kpi_label") or "")[:80],
                    "goal_cost": f.get("goal_cost") if isinstance(f.get("goal_cost"), (int, float)) else None,
                    # The Meta action type that IS this funnel's finish line on
                    # the Meta side (round 4r): the pair (meta_action, kpi) is
                    # the one mapping the campaign page may claim an exact
                    # event under. Empty means the funnel has no Meta reading.
                    "meta_action": str(f.get("meta_action") or "").strip()[:160]})
    return out


def funnel_mapping(doc: dict | None) -> dict:
    """Only unambiguous Meta action -> (GA4 event, label) associations.

    Conflicting event pairs have no exact mapping, independent of array
    order. Once a selected default funnel explicitly stores meta_action,
    its empty value means deliberately cleared, not legacy fallback.
    """
    d = doc or {}
    pairs: dict[str, dict[str, set[str]]] = {}

    def add(action, event, label):
        if action and event:
            pairs.setdefault(action, {}).setdefault(event, set()).add(label or event)

    for f in saved_funnels(d):
        add(f.get("meta_action"), f.get("kpi"), f.get("kpi_label"))
    default_id = str(d.get("funnel_default") or "")
    default = next((f for f in (d.get("funnels") or [])
                    if isinstance(f, dict) and str(f.get("id") or "") == default_id), None) if default_id else None
    # Pre-migration docs lack this field. Do not resurrect an explicit clear.
    managed = default is not None and "meta_action" in default
    if not managed:
        kpi = ((d.get("report_config") or {}).get("primary_kpi") or {})
        add((d.get("meta") or {}).get("primary_action"), kpi.get("ga4_event"), kpi.get("label"))
    out = {}
    for action, events in sorted(pairs.items()):
        if len(events) == 1:
            event, labels = next(iter(events.items()))
            out[action] = (event, sorted(labels)[0])
    return out


def apply_funnel(cfg: dict, funnel: dict) -> dict:
    """A copy of the resolved config with this saved funnel's steps and
    finish line in place of the default's. Everything else (channels,
    windows, source of truth) is untouched: a funnel view changes what
    the stages are, never what the client is."""
    import copy as _copy
    out = _copy.deepcopy(cfg)
    kpi = funnel.get("kpi") or ""
    out.setdefault("primary_kpi", {})["meta_action"] = funnel.get("meta_action") or ""
    mids = [m for m in funnel.get("steps") or [] if m and m != kpi]
    out["funnel_steps"] = [
        {"label": "Sessions", "source": "metric", "ref": "sessions"},
        {"label": "Engaged sessions", "source": "metric", "ref": "engagedSessions"},
    ] + [{"label": m.replace("_", " ").capitalize(), "source": "event", "ref": m} for m in mids]
    if kpi:
        out["funnel_steps"].append({"label": funnel.get("kpi_label") or kpi, "source": "event", "ref": kpi})
        out["primary_kpi"] = dict(out.get("primary_kpi") or {},
                                  ga4_event=kpi, label=funnel.get("kpi_label") or (out.get("primary_kpi") or {}).get("label") or "")
    return out


def set_config(slug: str, config_block: dict, ga4_live: bool = True) -> list[str]:
    """Write the config block. Returns validation problems; writes anyway.

    Deliberately not fail-closed. A half configured client should still collect
    data and still render what it can -- refusing the write would leave the
    account with no config at all, which is strictly worse. The problems are
    returned so the caller can show them, and validate_config() surfaces the
    same list on every read.
    """
    problems = validate_config(config_block, ga4_live=ga4_live)
    upsert(slug, {"report_config": config_block})
    return problems


def set_pipeline(slug: str, pipeline: dict) -> list[str]:
    """Write ONLY the client's outcome stages, leaving the rest of the config.

    Round 97. A client who asked for outcome stages did not ask to have
    their funnel, their KPI or their channel scope changed, and that is
    exactly the kind of write that looks successful and is discovered a week
    later. Only the pipeline key is sent; the merge keeps the rest as stored.
    """
    problems = validate_pipeline(pipeline)
    if problems:
        return problems
    # Audit SRC05-3: upsert merges nested maps, so writing the one key leaves
    # every other key of report_config as stored. Writing the resolved config
    # back stored the preset funnel and the derived KPI step as if chosen.
    upsert(slug, {"report_config": {"pipeline": pipeline}})
    return problems


def validate_config(cfg: dict, ga4_live: bool = True) -> list[str]:
    """Catch the mistakes that produce a plausible-looking wrong report.

    Each of these has a specific failure it prevents, and every one of them
    renders without erroring -- which is why they need checking rather than
    being left to blow up on their own.
    """
    problems: list[str] = []
    model = cfg.get("business_model")
    if model not in BUSINESS_MODELS:
        problems.append(f"business_model {model!r} is not one of {', '.join(BUSINESS_MODELS)}")

    kpi = cfg.get("primary_kpi") or {}
    # Round 151d: a client without Analytics names its result in each ad
    # platform instead; an empty GA4 event is not a problem for it.
    if ga4_live and not (kpi.get("ga4_event") or "").strip():
        problems.append("primary_kpi.ga4_event is empty: key events cannot be filtered to "
                        "this client's KPI, so every result count is every key event")
    if kpi.get("direction") not in ("minimize", "maximize"):
        problems.append("primary_kpi.direction must be minimize (CPA) or maximize (ROAS)")
    if kpi.get("direction") == "maximize" and not kpi.get("value_metric"):
        problems.append("direction is maximize but value_metric is unset: there is no "
                        "numerator for a return figure")

    steps = cfg.get("funnel_steps") or []
    if len(steps) < 2:
        problems.append("funnel_steps needs at least two steps; a drop needs two numbers")
    for s in steps:
        if s.get("source") not in ("metric", "event"):
            problems.append(f"funnel step {s.get('label') or s!r}: source must be metric or event")
        if not (s.get("ref") or "").strip():
            problems.append(f"funnel step {s.get('label') or s!r}: ref is empty")

    # Round 97: the pipeline is validated only when the client has one. A
    # client who never set one up is not misconfigured, they simply have no
    # outcome states yet, and the report says so rather than warning.
    if cfg.get("pipeline"):
        problems.extend(validate_pipeline(cfg["pipeline"]))

    # channels_in_scope being empty is NOT a problem anymore: the dashboard
    # falls back to GA4's own paid channel groups, which is automatic and
    # correct-by-default. The manual list remains as the override for scoping
    # to the channels the agency actually manages -- a commercial boundary GA4
    # cannot know. Flagging automation as an error taught users to distrust
    # the warnings box.

    w = cfg.get("report_window") or {}
    for k in ("primary", "trailing", "provisional_days"):
        if not isinstance(w.get(k), int) or w[k] < 0:
            problems.append(f"report_window.{k} must be a non-negative integer")
    if isinstance(w.get("primary"), int) and isinstance(w.get("trailing"), int) \
            and w["trailing"] < w["primary"]:
        problems.append("report_window.trailing is shorter than primary: the comparison "
                        "window would sit inside the reporting window")

    sot = cfg.get("source_of_truth") or {}
    if sot.get("authoritative") not in ("auto", "crm", "backend", "ga4", "pixel"):
        problems.append("source_of_truth.authoritative must be auto, crm, ga4 or pixel")
    if sot.get("authoritative") == "backend" and not (sot.get("backend_owner") or "").strip():
        problems.append("backend is the source of truth but backend_owner is unset: "
                        "reconciliation has nobody to get the verified number from")
    return problems
