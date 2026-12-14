"""The guarded sender for standard campaign types (Demand Gen, Shopping,
Display).

Round 39. portal/standard_plans.py compiles the operations; this module
is the only thing allowed to send them, under the same guards as every
other write: the service master switch, the client's own write opt in,
a budget that is a positive amount (the per client ceiling was removed in
round 47, see guards.assert_positive_budget), and proof that nothing in the
batch asks to serve.
The PMax executor's group-shape guard does not apply here (these types
have no asset groups), which is exactly why this is its own module
instead of a flag on that one: a guard that silently skips is a guard
nobody can trust.

validate_only asks Google to compile the whole mutate and create
nothing. Publishing (validate_only=False, dry_run=False) is called by
portal/standard_host.py's publish (the /c/<slug>/std/<ctype>/publish
route, round 48) after the host recompiles from fresh facts and the
approval's operation hash matches what was reviewed.
"""
from __future__ import annotations

import json

from .. import config
from . import guards
from .guards import WriteRefused, WriteRequest
from .pmax_v2 import assert_nothing_serves, created_names

GADS_BASE = "https://googleads.googleapis.com"


class StandardError(RuntimeError):
    pass


class StandardUnknown(StandardError):
    """Round 549: a real create whose answer was lost after the send (a
    timeout, a broken connection, an unreadable success body). Google may
    or may not have created the campaign. An UNKNOWN write_log row is
    already written under `run_id`; the caller reads the account back and
    never resends."""

    def __init__(self, message, *, run_id="", action=""):
        super().__init__(message)
        self.run_id = run_id
        self.action = action


def check(client, *, operations, fingerprint, customer_id, budget_micros,
          dry_run=True, note="") -> WriteRequest:
    """Run the guards for a standard campaign write and return the request.

    Matching the approval to what was reviewed is the host's job
    (standard_host.publish compares the operation hash); fingerprint is
    accepted here but not checked."""
    req = WriteRequest(client=client, action="create_standard",
                       customer_id=customer_id, budget_micros=budget_micros,
                       operations=list(operations or ()), assets={},
                       dry_run=dry_run, note=note)
    guards.assert_service_writes_enabled(req)
    guards.assert_write_enabled(req)
    guards.assert_positive_budget(req)
    assert_nothing_serves(operations)
    return req


def execute(client, *, operations, fingerprint, run_id="", actor="system",
            validate_only=True, dry_run=True, note="") -> dict:
    """Send exactly these operations, or say why they were not sent."""
    import requests

    from .. import auth
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise StandardError(f"No gads_customer_id on the registry row for {slug}")
    fp = fingerprint or {}
    if str(fp.get("customerId") or "") != customer_id:
        raise StandardError(
            "The compiled campaign was built for a different Google Ads "
            "account than the one this client now points at.")
    budget_micros = int(str(fp.get("budgetMicros") or fp.get("dailyBudgetMicros") or "0") or 0)
    kind = str(fp.get("type") or "STANDARD").lower()
    action = (f"validate_{kind}" if validate_only else f"create_{kind}")
    try:
        check(client, operations=operations, fingerprint=fp,
              customer_id=customer_id, budget_micros=budget_micros,
              dry_run=dry_run or validate_only, note=note)
    except WriteRefused as exc:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="REFUSED",
                     budget_micros=budget_micros,
                     payload={"operations": operations}, message=str(exc),
                     actor=actor)
        raise

    body = {"mutateOperations": list(operations), "partialFailure": False}
    if validate_only:
        body["validateOnly"] = True
    if dry_run and not validate_only:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="DRY_RUN",
                     budget_micros=budget_micros, payload=body,
                     message=f"{len(operations)} operations, not sent",
                     actor=actor)
        return {"status": "DRY_RUN", "operation_count": len(operations)}

    url = (f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}"
           f"/googleAds:mutate")
    headers = auth.google_ads_headers(client)

    def unknown(why):
        # Round 549: the send may have reached Google. Recorded as UNKNOWN
        # under the same run id, so the read back can close this very row.
        message = (f"No readable answer after the create was sent ({why}). "
                   "Whether the campaign exists is unknown until the account "
                   "is read back.")
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="UNKNOWN",
                     budget_micros=budget_micros,
                     payload={"operationCount": len(operations)},
                     message=message, actor=actor)
        return StandardUnknown(message, run_id=run_id, action=action)

    if validate_only:
        resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
    else:
        try:
            resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
        except requests.RequestException as exc:
            raise unknown(type(exc).__name__) from exc
    if not validate_only and _unanswered(resp.status_code):
        # Round 549: a 5xx or 408 can come back after Google committed the
        # mutate, so whether the campaign exists is unknown, not refused.
        # Round 550: so can a 499 (cancelled) and a 429 (rate limit).
        raise unknown(f"HTTP {resp.status_code}")
    if resp.status_code >= 400:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="ERROR",
                     budget_micros=budget_micros, payload=body,
                     message=resp.text[:2000], actor=actor)
        raise StandardError(resp.text[:2000])
    names = []
    line = ""
    if not validate_only:
        try:
            payload = resp.json() if resp.text else {}
        except (ValueError, AttributeError) as exc:
            raise unknown(f"unreadable success body, {type(exc).__name__}") from exc
        # Round 551 (Codex C549-1): a 200 that does not name what it created
        # (an empty body, {}, missing or partial results) proves nothing, so
        # it is unknown and the account is read back.
        try:
            names = created_names(payload, operations)
        except ValueError as exc:
            raise unknown(f"incomplete success body, {exc}") from exc
        line = audit.change_log_line(
            action, slug,
            f"Created {kind} campaign \"{note}\" "
            f"({budget_micros / 1_000_000:,.2f} budget)")
    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action=action,
                 status="VALIDATED" if validate_only else "APPLIED",
                 budget_micros=budget_micros,
                 resource_names=names,
                 payload={"operationCount": len(operations)},
                 message="validateOnly accepted" if validate_only else "created",
                 actor=actor)
    return {"status": "VALIDATED" if validate_only else "APPLIED",
            "operation_count": len(operations),
            "resource_names": names, "change_log_line": line}


def _unanswered(code) -> bool:
    """Round 550: an HTTP answer to a real create that does not say whether
    it landed: a 5xx, manage.UNANSWERED (408, 499), or a 429 (the rule
    pmax_host._failed_status already applies)."""
    from .manage import UNANSWERED
    return isinstance(code, int) and (code >= 500 or code in UNANSWERED or code == 429)
