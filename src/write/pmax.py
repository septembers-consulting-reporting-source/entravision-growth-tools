"""Performance Max campaign builder.

This is the capability Windsor and every other connector layer stops short of.
Their create_campaign takes channel_type search or display, and PMax audience
signals sit behind a different API they do not wrap. Owning this is the reason
the pipeline is worth building rather than renting.

Why PMax is harder than Search
------------------------------
Search is campaign -> ad group -> ad. PMax replaces the ad group with an
ASSET GROUP, and an asset group is not one object. Every headline, description
and image is created as its own Asset resource, then linked to the asset group
through an AssetGroupAsset row carrying a field_type. One campaign is roughly
twenty resources across five types.

So this module builds the whole thing as ONE atomic mutate.
`googleAds:mutate` accepts a list of operations with temporary negative
resource ids that later operations reference. Either every resource is created
or none is. There is no half built campaign to clean up by hand, which matters
a great deal when the alternative is a client seeing a broken campaign.

What this module deliberately does not do
-----------------------------------------
  * Enable anything. Everything is created PAUSED. See guards.assert_created_paused.
  * Upload image bytes. Images must already exist as Google Ads image assets;
    pass their resource names. Uploading is a separate concern with separate
    failure modes, and reusing a client's approved brand assets is usually right.
  * Retail listing groups. Add when a shopping client needs it.

2026-09-10 (round 6, the Studio integration). Two earlier omissions ended:

  * Search themes ride in the SAME atomic mutate as AssetGroupSignal
    operations. The old note kept signals out "so a signal failure cannot
    roll back a good campaign" -- the review-then-publish flow inverts that
    judgment: what the reviewer approved is exactly what must exist, so a
    theme Google refuses must roll back the campaign it was approved with.
  * Dates, location, language and the PRESENCE-only geo setting are now
    explicit parameters. A plan field this builder cannot express is refused
    upstream, never silently dropped.
"""

from __future__ import annotations

import json

from .. import config
from . import guards
from .guards import WriteRefused, WriteRequest

# auth, audit and requests are imported lazily inside create(). build_operations
# is a pure function and must stay importable without cloud SDKs installed, so
# the payload can be tested and reviewed anywhere.

GADS_BASE = "https://googleads.googleapis.com"

# Temp ids for the atomic mutate. Negative, and referenced by later operations
# in the same request. Google resolves them to real ids on success.
TMP_BUDGET = -1
TMP_CAMPAIGN = -2
TMP_ASSET_GROUP = -3

TEXT_FIELDS = ("HEADLINE", "LONG_HEADLINE", "DESCRIPTION", "BUSINESS_NAME")
IMAGE_FIELDS = ("LOGO", "MARKETING_IMAGE", "SQUARE_MARKETING_IMAGE")


class PmaxError(Exception):
    pass


def _rn(customer_id: str, kind: str, ident) -> str:
    return f"customers/{customer_id}/{kind}/{ident}"


def build_operations(customer_id: str, *, name: str, budget_micros: int,
                     final_url: str, assets: dict, bidding: dict,
                     url_expansion_opt_out: bool = True,
                     start_date: str = "", end_date: str = "",
                     location_id: str = "", language_id: str = "",
                     search_themes: list | None = None) -> list[dict]:
    """Assemble the full operation list. Pure function: no network, no auth.

    Being pure is what makes dry run meaningful and what makes this testable
    without touching a Google account.

    assets maps a field type to a list. Text fields take strings. Image fields
    take existing Asset resource names.

    bidding is either
        {"maximizeConversions": {"targetCpaMicros": 25000000}}
        {"maximizeConversionValue": {"targetRoas": 4.0}}

    start_date/end_date are YYYY-MM-DD in the ACCOUNT's timezone; empty means
    Google's defaults. location_id/language_id are full constant resource
    names (geoTargetConstants/2840, languageConstants/1000); empty means no
    criterion is written. search_themes is a list of theme strings, each an
    AssetGroupSignal in the same atomic mutate.
    """
    ops: list[dict] = []

    # 1. Budget. Not shared, so changing it can never affect another campaign.
    ops.append({"campaignBudgetOperation": {"create": {
        "resourceName": _rn(customer_id, "campaignBudgets", TMP_BUDGET),
        "name": f"{name} budget",
        "amountMicros": int(budget_micros),
        "deliveryMethod": "STANDARD",
        "explicitlyShared": False,
    }}})

    # 2. Campaign. PAUSED, always.
    campaign = {
        "resourceName": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
        "name": name,
        "status": "PAUSED",
        "advertisingChannelType": "PERFORMANCE_MAX",
        "campaignBudget": _rn(customer_id, "campaignBudgets", TMP_BUDGET),
        # Google requires this self declaration on every new campaign since
        # 2025-09-03; creation without it fails with FieldError.REQUIRED
        # (round 6b, from Codex's review). September does not sell or place
        # political advertising; the declaration is fixed, never a plan field.
        "containsEuPoliticalAdvertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
        # Brand guidelines are auto enabled for new PMax campaigns from API
        # v21 onward, and an enabled campaign demands its business name and
        # logos as CAMPAIGN level assets in the same request. This builder
        # links them at the asset group level, which is the documented
        # configuration when guidelines are OFF -- so guidelines are turned
        # off explicitly, not left to a version dependent default. Immutable
        # after creation; enabling them later is a human decision in the UI.
        "brandGuidelinesEnabled": False,
        # Round 6c, proven by Codex against the live endpoint:
        # urlExpansionOptOut is gone from the API. URL expansion is now an
        # asset automation setting, and the reviewer's choice rides through
        # it EXPLICITLY in both directions -- opted out by default, because
        # URL expansion lets Google send traffic to pages nobody chose,
        # which is a surprising default on a client account.
        "assetAutomationSettings": [{
            "assetAutomationType": "FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION",
            "assetAutomationStatus": "OPTED_OUT" if url_expansion_opt_out
                                     else "OPTED_IN",
        }],
    }
    # Dates: v23 replaced the date-only fields with datetimes in the
    # customer's timezone; a plan day becomes its bounds (see search.py).
    if start_date:
        campaign["startDateTime"] = f"{start_date} 00:00:00"
    if end_date:
        campaign["endDateTime"] = f"{end_date} 23:59:59"
    if location_id:
        # Presence only. "Presence or interest" quietly serves a local
        # client's ads to people researching the area from anywhere on earth,
        # and that is a decision a human should take in the Ads UI, not a
        # default this system writes.
        campaign["geoTargetTypeSetting"] = {"positiveGeoTargetType": "PRESENCE"}
    campaign.update(bidding)
    ops.append({"campaignOperation": {"create": campaign}})

    # 2b. Campaign criteria. Location and language are criteria resources,
    #     not campaign fields, and an unlinked campaign targets everywhere in
    #     every language -- the silent-drop failure this round exists to end.
    if location_id:
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
            "location": {"geoTargetConstant": location_id},
        }}})
    if language_id:
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
            "language": {"languageConstant": language_id},
        }}})

    # 3. Assets, one resource each. Text assets are created inline here; image
    #    assets are referenced by resource name and must already exist.
    text_temp_id = -100
    linkable: list[tuple[str, str]] = []  # (field_type, resource_name)

    for field_type in TEXT_FIELDS:
        for value in assets.get(field_type, []) or []:
            rn = _rn(customer_id, "assets", text_temp_id)
            ops.append({"assetOperation": {"create": {
                "resourceName": rn,
                "textAsset": {"text": value},
            }}})
            linkable.append((field_type, rn))
            text_temp_id -= 1

    for field_type in IMAGE_FIELDS:
        for resource_name in assets.get(field_type, []) or []:
            linkable.append((field_type, resource_name))

    # 4. Asset group. PAUSED, same reason as the campaign.
    ops.append({"assetGroupOperation": {"create": {
        "resourceName": _rn(customer_id, "assetGroups", TMP_ASSET_GROUP),
        "campaign": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
        "name": f"{name} assets",
        "finalUrls": [final_url],
        "status": "PAUSED",
    }}})

    # 5. Link every asset to the group with its field type. This is the step
    #    people miss: an Asset that exists but is not linked does nothing.
    for field_type, rn in linkable:
        ops.append({"assetGroupAssetOperation": {"create": {
            "assetGroup": _rn(customer_id, "assetGroups", TMP_ASSET_GROUP),
            "asset": rn,
            "fieldType": field_type,
        }}})

    # 6. Search themes, one AssetGroupSignal each, inside the same atomic
    #    mutate: the approved plan either exists whole or not at all.
    for theme in search_themes or []:
        ops.append({"assetGroupSignalOperation": {"create": {
            "assetGroup": _rn(customer_id, "assetGroups", TMP_ASSET_GROUP),
            "searchTheme": {"text": str(theme)},
        }}})

    return ops


def create(client: dict, *, name: str, budget_micros: int, final_url: str,
           assets: dict, bidding: dict, run_id: str = "", dry_run: bool = True,
           actor: str = "system", url_expansion_opt_out: bool = True,
           start_date: str = "", end_date: str = "", location_id: str = "",
           language_id: str = "", search_themes: list | None = None) -> dict:
    """Guarded, audited, atomic PMax creation.

    dry_run defaults to True. A caller must opt into spending money.

    Returns {"status", "operations", "resource_names", "change_log_line"}.
    """
    import requests

    from .. import auth
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise PmaxError(f"No gads_customer_id on the registry row for {slug}")

    ops = build_operations(
        customer_id, name=name, budget_micros=budget_micros, final_url=final_url,
        assets=assets, bidding=bidding, url_expansion_opt_out=url_expansion_opt_out,
        start_date=start_date, end_date=end_date, location_id=location_id,
        language_id=language_id, search_themes=search_themes,
    )

    req = WriteRequest(
        client=client, action="create_pmax", customer_id=customer_id,
        budget_micros=budget_micros, operations=ops, assets=assets,
        dry_run=dry_run, note=name,
    )

    # Guards first. A refusal is logged, because "nothing happened" and "a guard
    # stopped something expensive" must not look the same in the record.
    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_pmax", status="REFUSED", budget_micros=budget_micros,
                     payload={"operations": ops}, message=str(e), actor=actor)
        raise

    body = {"mutateOperations": ops}

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_pmax", status="DRY_RUN", budget_micros=budget_micros,
                     payload=body, message=f"{len(ops)} operations, not sent", actor=actor)
        return {"status": "DRY_RUN", "operations": ops, "resource_names": [],
                "change_log_line": ""}

    url = f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}/googleAds:mutate"

    # Round 768 (the round 767 review, note 1): the same three outcomes the
    # Search writer got in round 767. A lost answer (no answer, a 5xx, a 408
    # or 499, a body that cannot be read, a 200 without a receipt for every
    # operation) is one UNKNOWN row and GoogleUnknown: the campaign may
    # exist, so it is never called an error or a success and never sent
    # again from here. The publish path keeps its lock on that outcome.
    from .manage import UNANSWERED, GoogleUnknown, google_reasons

    def unknown(why, cause=None):
        said = (f"{why} The answer was lost, so the campaign may or may not have been created. "
                "Nothing will be sent again automatically. Check the account before trying again.")
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_pmax", status="UNKNOWN", budget_micros=budget_micros,
                     payload=body, message=said, actor=actor)
        lost = GoogleUnknown(said)
        lost.why = why  # the short cause, for the publish path's own sentence
        raise lost from cause

    # A sign in that fails happens before anything is sent: it raises as
    # before, outside the lost answer rule.
    headers = auth.google_ads_headers(client)
    try:
        resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
    except Exception as exc:  # noqa: BLE001 - any failure of the send is a lost answer
        unknown(f"Google did not answer ({type(exc).__name__}).", exc)

    code = getattr(resp, "status_code", None)
    if isinstance(code, int) and 400 <= code < 500 and code not in UNANSWERED:
        # Google's own reasons, each whole, then a count; never the cut body.
        try:
            reasons = google_reasons(str(resp.text or ""))
        except Exception:  # noqa: BLE001
            reasons = ""
        msg = (f"Google refused the campaign: {reasons} (HTTP {code})" if reasons else
               f"Google refused the campaign (HTTP {code}) and gave no reason that could be read.")
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_pmax", status="ERROR", budget_micros=budget_micros,
                     payload=body, message=msg, actor=actor)
        raise PmaxError(msg)
    if not isinstance(code, int) or not 200 <= code < 300:
        unknown(f"Google answered HTTP {code}, which does not say whether the campaign was created.")

    try:
        answer = resp.json()
        results = answer.get("mutateOperationResponses", [])
        flagged = bool(answer.get("partialFailureError") or answer.get("error"))
    except Exception as exc:  # noqa: BLE001
        unknown(f"Google answered with a body that could not be read ({type(exc).__name__}).", exc)
    if flagged:
        # The round 768 review, correction 2: a 200 that carries an error
        # beside its receipts is not a clean success (manage.send_mutate
        # reads it the same way).
        unknown("Google answered with an error beside its receipts.")
    # The round 768 review, correction 1: the receipts are read one for one
    # against the operations. An empty receipt is never skipped, so an extra
    # one cannot stand in for it.
    names = []
    for r in results if isinstance(results, list) else []:
        first = next(iter(r.values()), None) if isinstance(r, dict) else None
        names.append(first.get("resourceName") if isinstance(first, dict) else None)
    if len(names) != len(ops) or not all(isinstance(n, str) and n.strip() for n in names):
        unknown("Google did not return a receipt for every part of the campaign.")

    line = audit.change_log_line(
        "create_pmax", slug,
        f"Created Performance Max campaign \"{name}\" at "
        f"{budget_micros / 1_000_000:,.2f} per day",
    )
    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action="create_pmax", status="APPLIED", budget_micros=budget_micros,
                 resource_names=names, payload=body,
                 message=f"{len(names)} resources created", actor=actor)

    return {"status": "APPLIED", "operations": ops, "resource_names": names,
            "change_log_line": line}
