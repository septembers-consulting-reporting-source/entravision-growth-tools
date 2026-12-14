"""Create a conversion action in the platform: round 48 (Jefe).

Shaped exactly like search.py and pmax_v2.py so a reviewer who has read one
has read all three: a pure build_operations anyone can test without
credentials, and a guarded, audited create() that actually sends.

A conversion action is not a campaign. It records conversions and must be
ENABLED to collect any data at all; it shows no ad and spends no budget. So
the "created paused" campaign rule does not apply to it (guards exempts the
conversionActionOperation), and the real protections that do apply are the
same ones every write carries: the service write switch and the client's own
write_enabled opt-in must both say yes, Google validateOnly runs first, and
nothing is sent on a dry run.

Field shape is from Google's own "Add conversion action" sample and the
ConversionAction reference: a create needs a name and a type; category,
status, counting type and value settings round it out. We keep the surface
to what an operator building a lead or purchase action by hand actually
sets, and refuse anything outside a known-valid set rather than forwarding a
string Google will reject with an error nobody can act on.
"""

from __future__ import annotations

import json

from .. import config
from . import guards
from .guards import WriteRefused, WriteRequest

GADS_BASE = "https://googleads.googleapis.com"

# The types an operator creates by hand in a builder. Firebase, third party
# app analytics, Google Play and the store sales upload types are set up
# through their own integrations, not typed into a form, so they are not
# offered here. GA4 imported actions are created by the GA4 link, not here.
TYPES = {
    "WEBPAGE",        # a tag on the site fires it
    "WEBSITE_CALL",   # a call from a website phone number
    "CLICK_TO_CALL",  # a tap on a call asset or call-only ad
    "UPLOAD_CLICKS",  # offline / CRM conversions imported by click id
    "UPLOAD_CALLS",   # offline conversions imported against calls
}

# Categories Google accepts on a conversion action. Curated to the ones a
# lead, ecommerce or local operator actually picks; an unknown category is
# refused here rather than sent.
CATEGORIES = {
    "DEFAULT", "PAGE_VIEW", "PURCHASE", "SIGNUP", "LEAD", "DOWNLOAD",
    "ADD_TO_CART", "BEGIN_CHECKOUT", "SUBSCRIBE_PAID", "PHONE_CALL_LEAD",
    "IMPORTED_LEAD", "SUBMIT_LEAD_FORM", "BOOK_APPOINTMENT", "REQUEST_QUOTE",
    "GET_DIRECTIONS", "OUTBOUND_CLICK", "CONTACT", "ENGAGEMENT",
    "STORE_VISIT", "STORE_SALE", "QUALIFIED_LEAD", "CONVERTED_LEAD", "OTHER",
}

COUNTING_TYPES = {"ONE_PER_CLICK", "MANY_PER_CLICK"}


class ConversionActionError(Exception):
    pass


class ConversionActionUnknown(ConversionActionError):
    """Round 813 (circles audit Nov 14 rank 12, S4): Google's answer does not say
    whether the conversion action was created (a 5xx, a 408 or 499, or a 200
    without exactly one receipt). The write_log row is UNKNOWN, never ERROR, as
    in the Search and Performance Max writers. A subclass, so every caller that
    catches ConversionActionError still catches it; a caller that says "not
    created" checks for this class first."""
    outcome = "unknown"


UNKNOWN_SAID = (" The answer was lost, so the conversion action may or may not have been created. "
                "Nothing will be sent again automatically. Check the account before trying again.")


def _row_words(resp, raw: str) -> str:
    """Round 473 (round 472's optional note): a refused check's write_log
    words, the way send_mutate writes them: Google's sentence and the HTTP
    status for a 4xx with Google's JSON error, else the raw body as before.
    Never raises."""
    try:
        from .manage import _validate_words
        import requests
        said = _validate_words(requests.HTTPError(raw[:200], response=resp))
        return said if said.startswith("Google did not accept the check:") else raw
    except Exception:  # noqa: BLE001 - the row is written whatever happens
        return raw


def _unanswered():
    """The 4xx codes that are a lost answer, the Search writer's own list (manage.UNANSWERED)."""
    from .manage import UNANSWERED
    return UNANSWERED


def _rn(customer_id: str, kind: str, ident) -> str:
    return f"customers/{customer_id}/{kind}/{ident}"


def build_operations(customer_id: str, *, name: str, action_type: str,
                     category: str = "DEFAULT",
                     counting_type: str = "ONE_PER_CLICK",
                     default_value=None, always_use_default: bool = False,
                     view_through_days: int = 30) -> list:
    """One conversionActionOperation.create, validated locally first.

    The action is created ENABLED on purpose: a HIDDEN or REMOVED conversion
    action records nothing, so a "paused" one would be a broken one. This is
    the one create in the system that carries a serving-looking status, and
    guards.NON_SERVING_OPERATIONS is why that is allowed.
    """
    name = str(name or "").strip()
    if not (0 < len(name) <= 100):
        raise ConversionActionError(
            "A conversion action needs a name of 1 to 100 characters.")
    if action_type not in TYPES:
        raise ConversionActionError(
            f"Unsupported conversion action type {action_type!r}. "
            f"Choose one of: {', '.join(sorted(TYPES))}.")
    if category not in CATEGORIES:
        raise ConversionActionError(
            f"Unsupported conversion category {category!r}.")
    if counting_type not in COUNTING_TYPES:
        raise ConversionActionError(
            "Counting type must be ONE_PER_CLICK or MANY_PER_CLICK.")
    if not (isinstance(view_through_days, int) and 1 <= view_through_days <= 90):
        raise ConversionActionError(
            "The view-through window must be 1 to 90 days.")

    action = {
        "resourceName": _rn(customer_id, "conversionActions", -1),
        "name": name,
        "type": action_type,
        "category": category,
        "status": "ENABLED",
        "countingType": counting_type,
        "viewThroughLookbackWindowDays": view_through_days,
    }

    # Value settings only when a value was actually given. A default value of
    # zero with always-use-default on would tell Google every conversion is
    # worth nothing, which quietly breaks value bidding; leaving value
    # settings off lets each conversion carry its own value from the tag.
    if default_value is not None:
        try:
            val = float(default_value)
        except (TypeError, ValueError) as e:
            raise ConversionActionError(
                "Default conversion value must be a number.") from e
        if val < 0:
            raise ConversionActionError(
                "Default conversion value cannot be negative.")
        action["valueSettings"] = {
            "defaultValue": val,
            "alwaysUseDefaultValue": bool(always_use_default),
        }

    return [{"conversionActionOperation": {"create": action}}]


def create(client: dict, *, name: str, action_type: str,
           category: str = "DEFAULT", counting_type: str = "ONE_PER_CLICK",
           default_value=None, always_use_default: bool = False,
           view_through_days: int = 30, run_id: str = "",
           dry_run: bool = True, validate_only: bool = False,
           actor: str = "system") -> dict:
    """Guarded, audited creation of one conversion action.

    Three modes, same as the campaign builders:
      dry_run       build and audit locally, never touch Google. The test path.
      validate_only send to Google with validateOnly true. Nothing is written;
                    this is the release gate a reviewer runs before creating.
      real          send for real. Requires the service write switch and the
                    client's own write_enabled opt-in, checked by guards.

    Returns {"status", "operations", "resource_names", "change_log_line"}.
    """
    import requests

    from .. import auth
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise ConversionActionError(
            f"No gads_customer_id on the registry row for {slug}")

    ops = build_operations(
        customer_id, name=name, action_type=action_type, category=category,
        counting_type=counting_type, default_value=default_value,
        always_use_default=always_use_default, view_through_days=view_through_days)

    body = {"mutateOperations": ops}

    if dry_run and not validate_only:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action", status="DRY_RUN",
                     budget_micros=0, payload=body,
                     message="1 operation, not sent", actor=actor)
        return {"status": "DRY_RUN", "operations": ops, "resource_names": [],
                "change_log_line": ""}

    # A real send passes the write guards first. A validateOnly send does not:
    # it writes nothing, so gating it on write_enabled would stop a reviewer
    # from checking a client that has not been switched on yet. Either way the
    # guards run before a real write below.
    if not validate_only:
        # A conversion action carries no budget and no ad assets. budget_micros
        # 0 reads as "no budget on this write" to the positive-budget guard,
        # and empty assets make the shape guard a no-op.
        req = WriteRequest(
            client=client, action="create_conversion_action",
            customer_id=customer_id, budget_micros=0, operations=ops,
            assets={}, dry_run=False, note=name)
        try:
            guards.check(req)
        except WriteRefused as e:
            audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                         action="create_conversion_action", status="REFUSED",
                         budget_micros=0, payload={"operations": ops},
                         message=str(e), actor=actor)
            raise

    if validate_only:
        body["validateOnly"] = True

    url = f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}/googleAds:mutate"
    headers = auth.google_ads_headers(client)
    try:
        resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
    except Exception as exc:  # noqa: BLE001 - round 773 (SRC05-1): recorded, then raised as before
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action",
                     status="VALIDATE_ERROR" if validate_only else "UNKNOWN",
                     budget_micros=0, payload=body,
                     message=(f"Google did not answer ({type(exc).__name__})."
                              + ("" if validate_only else " The conversion action may or may not have been "
                                 "created; check the account before trying again.")),
                     actor=actor)
        if validate_only:
            raise
        # Round 813 (review B813-1): a lost answer is ConversionActionUnknown, never a plain
        # failure, so no caller says "not created"; the original error is its cause.
        raise ConversionActionUnknown(f"Google did not answer ({type(exc).__name__}), so it is not known whether "
                                      f"the conversion action for {slug} was created." + UNKNOWN_SAID) from exc

    code = getattr(resp, "status_code", None)
    plain_refusal = isinstance(code, int) and 400 <= code < 500 and code not in _unanswered()
    if not validate_only and not plain_refusal and not (isinstance(code, int) and 200 <= code < 300):
        # Round 813: an answered 5xx (or a 408, 499) does not say what happened.
        said = f"Google answered HTTP {code}, which does not say whether it was created." + UNKNOWN_SAID
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action", status="UNKNOWN",
                     budget_micros=0, payload=body, message=said, actor=actor)
        raise ConversionActionUnknown(f"Google did not say whether the conversion action for {slug} was created."
                                      + UNKNOWN_SAID)

    if resp.status_code >= 400:
        msg = resp.text[:1500]
        status = "VALIDATE_ERROR" if validate_only else "ERROR"
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action", status=status,
                     budget_micros=0, payload=body, message=_row_words(resp, msg) if validate_only else msg,
                     actor=actor)
        raise ConversionActionError(
            f"Google rejected the conversion action for {slug}: {msg}")

    if validate_only:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action", status="VALIDATED",
                     budget_micros=0, payload=body,
                     message="Google validateOnly passed", actor=actor)
        return {"status": "VALIDATED", "operations": ops, "resource_names": [],
                "change_log_line": ""}

    try:
        answer = resp.json()
        results = answer.get("mutateOperationResponses", [])
        flagged = bool(answer.get("partialFailureError") or answer.get("error"))
        # Round 813 (S4): read one for one; an empty receipt is never skipped.
        names = []
        for r in results if isinstance(results, list) else []:
            first = next(iter(r.values()), None) if isinstance(r, dict) else None
            names.append(first.get("resourceName") if isinstance(first, dict) else None)
    except Exception as exc:  # noqa: BLE001 - round 773 (review R773-1): an unreadable 200 is recorded, then raised
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action", status="UNKNOWN", budget_micros=0, payload=body,
                     message="Google answered in a form that could not be read. The conversion action may or "
                             "may not have been created; check the account before trying again.",
                     actor=actor)
        raise ConversionActionUnknown(f"Google answered in a form that could not be read, so it is not known "
                                      f"whether the conversion action for {slug} was created." + UNKNOWN_SAID) from exc

    if flagged or len(names) != len(ops) or not all(isinstance(n, str) and n.strip() for n in names):
        # Round 813 (S4): a 200 without a receipt for the one operation was
        # APPLIED with no resource before; it says nothing about the account.
        said = "Google did not return a receipt for the conversion action." + UNKNOWN_SAID
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_conversion_action", status="UNKNOWN",
                     budget_micros=0, payload=body, message=said, actor=actor)
        raise ConversionActionUnknown(f"Google did not say whether the conversion action for {slug} was created."
                                      + UNKNOWN_SAID)

    line = audit.change_log_line(
        "create_conversion_action", slug,
        f"Created conversion action \"{name}\" ({category}, {action_type})")
    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action="create_conversion_action", status="APPLIED",
                 budget_micros=0, resource_names=names, payload=body,
                 message=f"{len(names)} resource created", actor=actor)

    return {"status": "APPLIED", "operations": ops, "resource_names": names,
            "change_log_line": line}
