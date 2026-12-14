"""Round 502 (item 2 round C, decisions Oct 16 and Oct 22 2026): the two
Google Ads writes that make a new account: CreateCustomerClient under the
manager, then one billing setup on the new account.

Why a writer of its own. Every other Google write is judged per client
(guards.check: the client's write_enabled, the whole account fence). A new
account has no client until Google has made it, so these two writes pass an
agency gate instead (the round C plan):

  1. SEPT_WRITE_ENABLED, the service switch, as for every write;
  2. gads_account_create_send on the agency (orgs/<oid>, or the agency
     Google Ads document for September's own book): True only, off by
     default, set by Jefe only (no code path here or in the portal sets it);
  3. the manager the creation was prepared under is the manager connected now.

Owner and admin only is the route's job (round D, the Oct 22 permission map).

Both writes run validate first, then the real send, and have three outcomes,
exactly as send_mutate's (round 148): APPLIED (Google returned the receipt),
REFUSED (Google answered and refused; nothing was made) and UNKNOWN (no answer
that says what happened: read back by the caller, never resent). Every outcome
is one write_log row under client_slug "_create:<oid or _september>" and the
creation's run id. No email invitation is sent (decision Oct 22: no
emailAddress). No card or payment method detail is ever read or written: the
billing setup names an existing payments account only (item 2 question 3).
"""
from __future__ import annotations

import json
import re

import requests

from .. import auth, config
from . import audit, guards
from .manage import (NOT_SIGNED_IN, UNANSWERED, GoogleRefused, GoogleUnknown, _text, _validate_said,
                     google_sentence)

ACTION_CREATE = "create_customer_client"
ACTION_BILLING = "create_billing_setup"
FLAG = "gads_account_create_send"

_CID = re.compile(r"\d{10}")
_PAY = re.compile(r"\d{4}-\d{4}-\d{4}-\d{4}|\d{1,20}")


def _digits(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def audit_slug(oid: str) -> str:
    """The write_log client_slug for a creation: there is no client yet."""
    # Review S502-9: September's own book can never share an agency's slug.
    return "_create:" + (str(oid or "") or "_september")


def _identity(oid: str, mcc: str) -> dict:
    """The agency sign in through the manager (auth.resolve_gads_identity, mcc mode)."""
    return {"client_slug": audit_slug(oid), "gads_mode": "mcc", "gads_login_customer_id": _digits(mcc)}


def gate_reason(flag, rec_mcc, connected_mcc) -> str:
    """'' when the agency gate passes, else the plain reason (nothing sent)."""
    if not config.WRITE_ENABLED:
        return ("Writes are disabled service wide. SEPT_WRITE_ENABLED is not set to true. "
                "Nothing was sent.")
    if flag is not True:
        return ("Creating Google Ads accounts is not turned on for this agency yet. "
                "Nothing was sent.")
    rec, now = _digits(rec_mcc), _digits(connected_mcc)
    if not _CID.fullmatch(rec) or rec != now:
        return ("The manager account connected now is not the one this account was prepared under. "
                "Nothing was sent.")
    return ""


def customer_client_body(rec: dict, validate_only: bool) -> dict:
    """CreateCustomerClient's body: name, currency and time zone only. No
    emailAddress (no invitation), no accessRole, no test account flag."""
    return {"customerClient": {"descriptiveName": str(rec.get("name") or ""),
                               "currencyCode": str(rec.get("currency") or ""),
                               "timeZone": str(rec.get("time_zone") or "")},
            "validateOnly": bool(validate_only)}


def billing_setup_body(customer_id: str, payments_account_id: str, validate_only: bool) -> dict:
    """One billing setup on an existing payments account, starting now."""
    cid, pid = _digits(customer_id), str(payments_account_id or "")
    if not _CID.fullmatch(cid) or not _PAY.fullmatch(pid):
        raise ValueError("bad account or payments account id")
    return {"operation": {"create": {"paymentsAccount": f"customers/{cid}/paymentsAccounts/{pid}",
                                     "startTimeType": "NOW"}},
            "validateOnly": bool(validate_only)}


def said(exc) -> str:
    """Review S502-3: words a person may see for a failed check or send:
    Google's own sentence for a 4xx refusal, else a plain sentence. The
    exception's full text (a URL, a host) stays in write_log only."""
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if isinstance(code, int) and 400 <= code < 500 and code not in UNANSWERED:
        try:
            body = _text(response)
            if isinstance(json.loads(body), dict):
                words = google_sentence(body)
                if words and words != body[:300]:
                    return words[:300]
        except Exception:  # noqa: BLE001
            pass
        return f"Google Ads refused it (HTTP {code})."
    if isinstance(exc, GoogleRefused):
        return str(exc)[:300] if getattr(exc, "by", "google") == "google" else NOT_SIGNED_IN
    if isinstance(exc, guards.WriteRefused):
        return str(exc)[:300]
    return "Google Ads could not be reached for it."


def created_id(names) -> str:
    """The new account's 10 digit id from CreateCustomerClient's receipt, or ''."""
    for n in names or []:
        m = re.fullmatch(r"customers/(\d{10})", str(n or ""))
        if m:
            return m.group(1)
    return ""


def _refuse_gate(oid, customer, action, run_id, actor, why, payload):
    audit.record(run_id=run_id, client_slug=audit_slug(oid), customer_id=customer, action=action,
                 status="REFUSED", budget_micros=0, payload=payload, message=why, actor=actor)
    raise guards.WriteRefused(why)


def send_create(oid: str, connected_mcc: str, rec: dict, actor: str, *, flag, run_id: str,
                validate_only: bool = True) -> dict:
    """CreateCustomerClient under the manager the record was prepared under.
    validate_only: Google checks it and nothing is made (VALIDATED, or
    VALIDATE_ERROR and the original exception). A real send: APPLIED with
    {"customerId"}, GoogleRefused or GoogleUnknown."""
    mcc = _digits((rec or {}).get("mcc"))
    body = customer_client_body(rec or {}, validate_only)
    why = gate_reason(flag, mcc, connected_mcc)
    if why:
        _refuse_gate(oid, mcc, ACTION_CREATE, run_id, actor, why, body)
    url = f"https://googleads.googleapis.com/{config.GADS_API_VERSION}/customers/{mcc}:createCustomerClient"
    out = _send(oid, mcc, mcc, url, body, actor, action=ACTION_CREATE, run_id=run_id,
                validate_only=validate_only, message=f"create account {body['customerClient']['descriptiveName']}",
                receipt=lambda r: [n for n in [r.get("resourceName")]
                                   if n and re.fullmatch(r"customers/\d{10}", str(n))])
    if not validate_only:
        # _send wrote UNKNOWN for any receipt that is not one account id.
        out["customerId"] = created_id(out["resourceNames"])
    return out


def send_billing(oid: str, connected_mcc: str, rec: dict, payments_account_id: str, actor: str, *, flag,
                 run_id: str, validate_only: bool = True) -> dict:
    """One billing setup on the created account (rec['customer_id']). The
    caller passes a payments account id taken from Google's own list, never
    one a person typed (review S502-1)."""
    mcc = _digits((rec or {}).get("mcc"))
    cid = _digits((rec or {}).get("customer_id"))
    why = gate_reason(flag, mcc, connected_mcc)
    if why:
        # Review S502-1: the refused row never carries the payments account id.
        _refuse_gate(oid, cid, ACTION_BILLING, run_id, actor, why, {"refused": "before the body was built"})
    body = billing_setup_body(cid, payments_account_id, validate_only)
    url = f"https://googleads.googleapis.com/{config.GADS_API_VERSION}/customers/{cid}/billingSetups:mutate"
    pattern = re.compile(rf"customers/{cid}/billingSetups/\d+")
    return _send(oid, mcc, cid, url, body, actor, action=ACTION_BILLING, run_id=run_id,
                 validate_only=validate_only, message="create billing setup",
                 receipt=lambda r: [n for n in [(r.get("result") or {}).get("resourceName")]
                                    if n and pattern.fullmatch(str(n))])


def _send(oid, mcc, customer, url, body, actor, *, action, run_id, validate_only, message, receipt) -> dict:
    """send_mutate's outcome split (round 148) for one call at its own address."""
    run_id = str(run_id or "")[:120]
    slug = audit_slug(oid)

    def row(status, **kw):
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer, action=action, status=status,
                     budget_micros=0, payload=body, actor=actor, **kw)

    if validate_only:
        try:
            response = requests.post(url, headers=auth.google_ads_headers(_identity(oid, mcc)),
                                     data=json.dumps(body), timeout=60)
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError("not an object")
        except Exception as exc:
            row("VALIDATE_ERROR", message=_validate_said(exc))
            raise
        row("VALIDATED", message=message)
        return {"status": "VALIDATED", "resourceNames": []}

    def refuse(sentence, response, why, by="google", detail=""):
        said = ("Google refused the change: " + sentence) if by == "google" else (
            "Not sent: " + sentence + (f" ({detail})" if detail else ""))
        row("REFUSED", message=said[:500])
        raise GoogleRefused(sentence, response=response, why=why, by=by)

    def unknown(why, cause=None):
        row("UNKNOWN", message=str(why)[:500])
        raise GoogleUnknown(why) from cause

    try:
        headers = auth.google_ads_headers(_identity(oid, mcc))
    except Exception as exc:  # noqa: BLE001 - nothing reached Google Ads
        refuse(NOT_SIGNED_IN, None, "not sent", by="september", detail=type(exc).__name__)
    try:
        response = requests.post(url, headers=headers, data=json.dumps(body), timeout=60)
    except Exception as exc:  # noqa: BLE001
        unknown(f"Google did not answer ({type(exc).__name__}).", exc)
    code = getattr(response, "status_code", None)
    if isinstance(code, int) and 400 <= code < 500 and code not in UNANSWERED:
        refuse(google_sentence(_text(response)) or f"Google refused the change ({code}).", response, f"HTTP {code}")
    if not isinstance(code, int) or not 200 <= code < 300:
        unknown(f"Google answered HTTP {code}, which does not say whether the change was applied.")
    try:
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("not an object")
    except Exception as exc:  # noqa: BLE001
        unknown(f"Google answered with a body that could not be read ({type(exc).__name__}).", exc)
    names = receipt(result)
    if len(names) != 1:
        unknown("Google did not return a receipt for the change. Check the account before retrying.")
    row("APPLIED", resource_names=names, message=message)
    return {"status": "APPLIED", "resourceNames": names}
