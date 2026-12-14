"""The guarded executor for a v2 Performance Max plan.

Round 34. The v2 compiler emits a whole campaign as one atomic mutate:
budget, campaign, criteria, conversion goal configuration, and then N
asset groups each with its own text, images, video, search themes,
audience signal and product partitions.

The existing guards were written for a build with exactly one asset
group, and three of them cannot see a v2 plan correctly:

* `assert_asset_shape` returns immediately when `req.assets` is empty,
  and a v2 request has no flat asset dict to hand it.
* `LIMITS` is one flat table. Two groups with three headlines each
  present as six and pass, while a group with ZERO headlines is invisible
  because another group made up the count. Google fails the whole mutate
  on that, atomically, after the operator has approved it.
* `assert_created_paused` only inspects `create` bodies. A v2 plan also
  emits `update` operations, and an update that set a serving status
  would walk straight past it.

So this module adds the three checks the flat guards cannot express and
then runs the existing ones, rather than replacing them. Money and
permission are still judged by `guards.check`; what is added here is
shape, per group, read from the operations that will ACTUALLY be sent.

## Why the shape is read from the operations, not the plan

The plan is what someone asked for. The operations are what Google will
receive. Between the two sits a compiler, and the entire reason this
executor exists is that the approved thing and the sent thing must be
provably identical. Counting headlines from the plan would check the
compiler's input against the compiler's own rules; counting them from the
operations checks the output.

## What this never does

It never builds operations. It receives them, checks them, and posts
them. `pmax.create` rebuilds a campaign from keyword arguments and has no
parameter for audiences, merchant settings, listing groups, goal mode,
targets or four of the five automations, so routing a v2 plan through it
would publish a DIFFERENT campaign than the one approved, silently. That
is the mistake this module exists to make impossible.
"""
import json
import re

from . import guards
from .guards import WriteRefused, WriteRequest

GADS_BASE = "https://googleads.googleapis.com"

# Google's per asset group requirements, as counts. The flat LIMITS table
# says the same thing for one group; this one is applied group by group.
# Round 36: Google's asset requirements table, in full, for a campaign with
# brand guidelines OFF (the only configuration this compiler emits). The
# portal's pmax_plan.py holds the same numbers and a test asserts they agree.
GROUP_LIMITS = {
    "HEADLINE": {"min": 3, "max": 15, "chars": 30},
    "LONG_HEADLINE": {"min": 1, "max": 5, "chars": 90},
    "DESCRIPTION": {"min": 2, "max": 5, "chars": 90},
    "BUSINESS_NAME": {"min": 1, "max": 1, "chars": 25},
    "LOGO": {"min": 1, "max": 5, "chars": None},
    "LANDSCAPE_LOGO": {"min": 0, "max": 20, "chars": None},
    "MARKETING_IMAGE": {"min": 1, "max": 20, "chars": None},
    "SQUARE_MARKETING_IMAGE": {"min": 1, "max": 20, "chars": None},
    "PORTRAIT_MARKETING_IMAGE": {"min": 0, "max": 20, "chars": None},
    "YOUTUBE_VIDEO": {"min": 0, "max": 15, "chars": None},
}
SHORT_DESCRIPTION_CHARS = 60   # AssetGroupError.SHORT_DESCRIPTION_REQUIRED


class PmaxV2Error(RuntimeError):
    """Google refused the mutate, or the response was not one."""


class PmaxUnknown(PmaxV2Error):
    """Round 550: a real create whose answer was lost after the send (a
    timeout, a broken connection, a 5xx or 408, an unreadable success
    body). Google may or may not have created the campaign. An UNKNOWN
    write_log row is already written under `run_id`; the caller reads the
    account back and never resends."""

    def __init__(self, message, *, run_id="", action=""):
        super().__init__(message)
        self.run_id = run_id
        self.action = action


def group_shapes(operations) -> dict:
    """What each asset group will actually contain, per field type.

    Walks the operations rather than the plan. Text assets are created in
    the same mutate under temporary resource names, so their strings are
    resolved from the create operations and measured; images and videos
    are references to assets that already exist, so only their count is
    checked here, their dimensions having been judged at compile time
    against the catalog."""
    texts, groups, names = {}, {}, {}
    for op in operations or ():
        for kind, body in (op or {}).items():
            create = body.get("create") if isinstance(body, dict) else None
            if not isinstance(create, dict):
                continue
            if kind == "assetOperation":
                value = (create.get("textAsset") or {}).get("text")
                if isinstance(value, str):
                    texts[create.get("resourceName")] = value
            elif kind == "assetGroupOperation":
                names[create.get("resourceName")] = create.get("name") or "?"
    for op in operations or ():
        link = (op or {}).get("assetGroupAssetOperation", {})
        create = link.get("create") if isinstance(link, dict) else None
        if not isinstance(create, dict):
            continue
        group = create.get("assetGroup")
        field = str(create.get("fieldType") or "")
        bucket = groups.setdefault(group, {})
        bucket.setdefault(field, []).append(texts.get(create.get("asset")))
    for group in names:
        # Audit src06-5: a created group with no links at all is still a
        # group, and it is the one that misses every minimum.
        groups.setdefault(group, {})
    return {group: {"name": names.get(group, group), "fields": fields}
            for group, fields in groups.items()}


def assert_group_shape(operations) -> None:
    """Guard: every asset group meets Google's requirements ON ITS OWN.

    A multi resource mutate is atomic, so one short group fails the whole
    campaign after approval. The message names the group, because "a
    headline is missing" across five groups is not actionable."""
    shapes = group_shapes(operations)
    if not shapes:
        raise WriteRefused(
            "Refused: no asset group assets were found in the operations, so "
            "the campaign's shape could not be checked. This is not an empty "
            "campaign; it is an unreadable one.")
    problems = []
    for _resource, shape in sorted(shapes.items(), key=lambda kv: str(kv[0])):
        label = shape["name"]
        for field, spec in GROUP_LIMITS.items():
            values = shape["fields"].get(field, [])
            n = len(values)
            if n < spec["min"]:
                problems.append(f"{label}: {field} has {n}, Google requires at "
                                f"least {spec['min']}")
            if n > spec["max"]:
                problems.append(f"{label}: {field} has {n}, the maximum is "
                                f"{spec['max']}")
            if spec["chars"]:
                for value in values:
                    if isinstance(value, str) and len(value) > spec["chars"]:
                        problems.append(
                            f"{label}: {field} is {len(value)} characters, over "
                            f"by {len(value) - spec['chars']}: "
                            f"{value[:spec['chars']]}...")
        descriptions = [v for v in shape["fields"].get("DESCRIPTION", []) if isinstance(v, str)]
        if descriptions and not any(len(v) <= SHORT_DESCRIPTION_CHARS for v in descriptions):
            problems.append(f"{label}: no description is {SHORT_DESCRIPTION_CHARS} "
                            f"characters or fewer (Google: SHORT_DESCRIPTION_REQUIRED)")
        unknown = set(shape["fields"]) - set(GROUP_LIMITS)
        if unknown:
            problems.append(f"{label}: unsupported asset roles "
                            f"{', '.join(sorted(unknown))}")
    if problems:
        raise WriteRefused("These asset groups will not pass Google's "
                           "requirements:\n  - " + "\n  - ".join(problems))


# Resources whose `status` decides whether something SERVES. A conversion
# goal, a budget or a criterion also carry a status, and theirs has to be
# ENABLED for the campaign to work at all: a custom conversion goal
# created paused would simply not be the goal. Checking every status
# alike would refuse a correct campaign, which is how a safety rule stops
# being obeyed.
SERVING_KINDS = ("campaignOperation", "assetGroupOperation", "adOperation",
                 "adGroupOperation", "adGroupAdOperation")


def assert_operation_order(operations) -> None:
    """Guard: the request is ordered the way Google evaluates it.

    From performance-max/structure-requests and /batch-processing, read
    in full: every AssetOperation comes before every
    AssetGroupAssetOperation, because the server batches consecutive
    AssetGroupAssetOperations and checks each group's minimums at the end
    of a batch, so a create in the middle of the links ends a batch early
    and fails the request on a minimum the rest would have met; an
    AssetGroup and its AssetGroupAssets are sequential with nothing in
    between; and nothing references a resource before the operation that
    creates it. A request that violates any of these is refused HERE, not
    discovered as an opaque AssetGroupError after approval."""
    ops = list(operations or ())
    kinds = []
    for op in ops:
        keys = list((op or {}).keys())
        kinds.append(keys[0] if keys else "")
    last_asset = max((i for i, k in enumerate(kinds) if k == "assetOperation"), default=-1)
    first_link = min((i for i, k in enumerate(kinds) if k == "assetGroupAssetOperation"), default=len(ops))
    if last_asset > first_link:
        raise WriteRefused(
            "Refused: an asset create appears after an asset group link "
            f"(operation {last_asset + 1} after operation {first_link + 1}). "
            "Google evaluates the group's minimums at the end of each run "
            "of links, so this request would fail on a minimum the later "
            "assets were meant to satisfy. Every asset must be created "
            "before the first link.")
    created = set()
    for i, op in enumerate(ops):
        body = op.get(kinds[i]) if isinstance(op, dict) else None
        create = body.get("create") if isinstance(body, dict) else None
        if not isinstance(create, dict):
            continue
        if kinds[i] == "assetGroupAssetOperation":
            group = create.get("assetGroup")
            if group not in created:
                raise WriteRefused(
                    f"Refused: operation {i + 1} links an asset to {group} "
                    "before the operation that creates that asset group.")
            if i > 0 and kinds[i - 1] not in ("assetGroupOperation", "assetGroupAssetOperation"):
                raise WriteRefused(
                    f"Refused: operation {i + 1} is an asset group link that "
                    f"follows a {kinds[i - 1]}, so the group and its links are "
                    "not sequential. Google requires them to be.")
            if kinds[i - 1] == "assetGroupOperation":
                before = (ops[i - 1].get("assetGroupOperation") or {}).get("create")
                if not isinstance(before, dict):
                    # Audit src06-5: an update (or remove) here was a KeyError.
                    raise WriteRefused(
                        f"Refused: operation {i + 1} is an asset group link that "
                        f"follows operation {i}, an asset group operation that is "
                        "not a create (an update or a remove), so the group and "
                        "its links are not sequential. Google requires them to be.")
                previous = before.get("resourceName")
                if previous != group:
                    raise WriteRefused(
                        f"Refused: operation {i + 1} links to {group} but "
                        f"follows the creation of {previous}.")
        name = create.get("resourceName")
        if name:
            created.add(name)


def assert_nothing_serves(operations) -> None:
    """Guard: nothing that can SERVE is created or updated serving.

    The existing guard reads `create` only. A v2 plan also emits update
    operations, so one carrying a serving status on a campaign or an
    asset group would walk straight past it."""
    for op in operations or ():
        for kind, body in (op or {}).items():
            if kind not in SERVING_KINDS or not isinstance(body, dict):
                continue
            for shape in ("create", "update"):
                value = body.get(shape)
                if not isinstance(value, dict):
                    continue
                status = str(value.get("status", ""))
                if status in guards.SERVING:
                    raise WriteRefused(
                        f"Refused: an operation would {shape} "
                        f"{value.get('name', 'a resource')} with a serving "
                        f"status. This system only ever creates paused.")


def assert_matches_approval(operations, fingerprint) -> None:
    """Guard: the operations are byte for byte the approved ones.

    The approval screen showed a person a campaign. The hash in the
    fingerprint is of the operations that produced that screen. If the
    two disagree now, something recompiled between approval and publish,
    and what would be sent is not what was agreed."""
    import hashlib
    want = str((fingerprint or {}).get("operationsSha256") or "")
    if not want:
        raise WriteRefused("Refused: the approval carries no operation "
                           "fingerprint, so what is about to be sent cannot "
                           "be shown to be what was approved.")
    got = hashlib.sha256(json.dumps(operations, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()
    if got != want:
        raise WriteRefused(
            "Refused: the campaign changed after it was approved. Reload the "
            "builder, review the campaign again and re-approve it.")


def check(client, *, operations, fingerprint, customer_id, budget_micros,
          dry_run=True, note="") -> WriteRequest:
    """Every guard, in the order that gives the most useful refusal.

    Permission before money, money before shape, shape before identity:
    a client who never opted in should hear that, not a headline length
    complaint."""
    req = WriteRequest(client=client, action="create_pmax_v2",
                       customer_id=customer_id, budget_micros=budget_micros,
                       operations=list(operations or ()), assets={},
                       dry_run=dry_run, note=note)
    guards.assert_service_writes_enabled(req)
    guards.assert_write_enabled(req)
    guards.assert_positive_budget(req)
    assert_nothing_serves(operations)
    assert_operation_order(operations)
    assert_group_shape(operations)
    assert_matches_approval(operations, fingerprint)
    return req


def execute(client, *, operations, fingerprint, run_id="", actor="system",
            validate_only=True, dry_run=True, note="") -> dict:
    """Send exactly these operations, or say why they were not sent.

    `validate_only` asks Google to compile the mutate and report what it
    would reject without creating anything. It is not a substitute for
    the guards above: Google will happily validate a campaign that this
    system's own rules refuse."""
    import requests

    from .. import auth, config
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise PmaxV2Error(f"No gads_customer_id on the registry row for {slug}")
    fp = fingerprint or {}
    if str(fp.get("customerId") or "") != customer_id:
        raise PmaxV2Error(
            "The approved campaign was built for a different Google Ads "
            "account than the one this client now points at.")
    budget_micros = int(str(fp.get("budgetMicros") or "0") or 0)

    action = "validate_pmax_v2" if validate_only else "create_pmax_v2"
    try:
        check(client, operations=operations, fingerprint=fp,
              customer_id=customer_id, budget_micros=budget_micros,
              dry_run=dry_run or validate_only, note=note)
    except WriteRefused as exc:
        # A refusal is recorded. "Nothing happened" and "a guard stopped
        # something expensive" must never look the same in the record.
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
        return {"status": "DRY_RUN", "resource_names": [],
                "operation_count": len(operations), "change_log_line": ""}

    url = (f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}"
           f"/googleAds:mutate")
    headers = auth.google_ads_headers(client)

    def unknown(why):
        # Round 550: the send may have reached Google. Recorded as UNKNOWN
        # under the same run id, so the read back can close this very row.
        message = (f"No readable answer after the create was sent ({why}). "
                   "Whether the campaign exists is unknown until the account "
                   "is read back.")
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="UNKNOWN",
                     budget_micros=budget_micros,
                     payload={"operationCount": len(operations)},
                     message=message, actor=actor)
        return PmaxUnknown(message, run_id=run_id, action=action)

    if validate_only:
        resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
    else:
        try:
            resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
        except requests.RequestException as exc:
            raise unknown(type(exc).__name__) from exc
        if _unanswered(resp.status_code):
            # A 5xx, 408, 429 or 499 can come back after Google committed
            # the mutate, so it is not a refusal.
            raise unknown(f"HTTP {resp.status_code}")
    if resp.status_code >= 400:
        # Round 104: Google's refusal is a JSON body that lists EVERY error
        # with its trigger. Cut at 1500 bytes it stopped parsing, and the
        # operator saw a truncated blob instead of the search theme Google
        # named. The exception keeps the whole body (the reader decides what
        # to show); the write_log row keeps its first 2,000 characters
        # (audit.record).
        message = resp.text[:20000]
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="ERROR", budget_micros=budget_micros,
                     payload=body, message=message, actor=actor)
        raise PmaxV2Error(message)

    if validate_only:
        payload = resp.json() if resp.content else {}
    else:
        try:
            payload = resp.json() if resp.content else {}
            if not isinstance(payload, dict):
                raise ValueError("the body is not an object")
        except ValueError as exc:
            raise unknown(f"unreadable success body, {type(exc).__name__}") from exc
    if validate_only:
        names = []
    else:
        # Round 551 (Codex C549-1): a 200 that does not name what it created
        # proves nothing, so it is unknown and the account is read back.
        try:
            names = created_names(payload, operations)
        except ValueError as exc:
            raise unknown(f"incomplete success body, {exc}") from exc
    if validate_only:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="VALIDATED",
                     budget_micros=budget_micros, payload=body,
                     message=f"{len(operations)} operations accepted by Google",
                     actor=actor)
        return {"status": "VALIDATED", "resource_names": [],
                "operation_count": len(operations), "change_log_line": ""}

    line = audit.change_log_line(
        "create_pmax_v2", slug,
        f"Created Performance Max campaign \"{note}\" with "
        f"{fp.get('assetGroupCount', '?')} asset groups at "
        f"{budget_micros / 1_000_000:,.2f} per day, paused")
    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action=action, status="APPLIED", budget_micros=budget_micros,
                 resource_names=names, payload=body,
                 message=f"{len(names)} resources created", actor=actor)
    return {"status": "APPLIED", "resource_names": names,
            "operation_count": len(operations), "change_log_line": line}


CAMPAIGN_RESOURCE = re.compile(r"customers/\d+/campaigns/\d+")


def created_names(payload, operations) -> list:
    """Round 551 (Codex C549-1): the resource names a real create's 200
    answer proves. One result per operation (partialFailure is off, so a
    whole answer has exactly that many), each naming one resource, and one
    of them the campaign. Anything less raises ValueError: the caller
    records UNKNOWN and reads the account back instead of APPLIED. Shared
    with the standard builder's writer."""
    if not isinstance(payload, dict):
        raise ValueError("the body is not an object")
    results = payload.get("mutateOperationResponses")
    count = len(list(operations or ()))
    if not isinstance(results, list) or len(results) != count:
        got = len(results) if isinstance(results, list) else "no"
        raise ValueError(f"{got} results for {count} operations")
    names = []
    for result in results:
        value = next(iter(result.values())) if isinstance(result, dict) and len(result) == 1 else None
        name = value.get("resourceName") if isinstance(value, dict) else None
        if not isinstance(name, str) or not name.startswith("customers/"):
            raise ValueError("a result names no resource")
        names.append(name)
    if not any(CAMPAIGN_RESOURCE.fullmatch(n) for n in names):
        raise ValueError("no campaign was named")
    return names


def _unanswered(code) -> bool:
    """Round 550: an HTTP answer to a real create that does not say whether
    it landed: a 5xx, manage.UNANSWERED (408, 499), or a 429 (the rule
    pmax_host._failed_status already applies)."""
    from .manage import UNANSWERED
    return isinstance(code, int) and (code >= 500 or code in UNANSWERED or code == 429)
