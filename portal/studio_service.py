"""September Studio boundary. No credentials or direct ad writes in this module.

The host supplies identity, persistence and its existing guarded Google executor.
See portal/studio_host.py for the host contract. Python 3.10+, Flask host.
"""
from datetime import date
from urllib.parse import urlsplit
import math
import re


class InvalidPlan(ValueError):
    pass


# A Search campaign can carry many ad groups. This is the builder's cap, not
# Google's much larger one; a plan past it is almost always a runaway loop or
# a tampered payload, so it is refused before it reaches validateOnly.
MAX_AD_GROUPS = 100


def validate_plan(plan, context):
    """Validate untrusted exported JSON against a freshly read server context.

    context uses the frontend context schema plus server asset registry and
    supportedCampaignTypes. Returns the same plan; never invents missing data.
    Google validate_only remains mandatory after this validation.
    """
    def need(condition, message):
        if not condition:
            raise InvalidPlan(message)

    def text(value, limit, label):
        need(isinstance(value, str) and bool(value.strip()) and len(value) <= limit,
             f"Invalid {label}.")

    def copy(values, minimum, maximum, length, label):
        need(isinstance(values, list) and minimum <= len(values) <= maximum,
             f"Invalid {label} count.")
        for value in values:
            text(value, length, label)
        need(len(set(v.casefold() for v in values)) == len(values), f"Duplicate {label}.")

    need(isinstance(plan, dict), "Plan must be an object.")
    need(plan.get("schemaVersion") == 1 and plan.get("kind") == "campaign_draft", "Unknown schema.")
    for field, key in [("clientSlug", "slug"), ("customerId", "customerId"),
                       ("currency", "currency"), ("contextRevision", "contextRevision")]:
        need(plan.get(field) == context.get(key) and context.get(key) is not None,
             f"Stale or mismatched {field}.")
    need(context["currency"] == context.get("accountCurrency"), "Native account currency mismatch.")
    text(plan.get("id"), 100, "draft id")
    need(type(plan.get("revision")) is int and plan["revision"] > 0, "Invalid revision.")
    c = plan.get("campaign")
    need(isinstance(c, dict), "Missing campaign.")
    need(c.get("type") in ("SEARCH", "PERFORMANCE_MAX"), "Unsupported campaign type.")
    need(c["type"] in context.get("supportedCampaignTypes", []), "Account integration has not enabled this campaign type.")
    need(c.get("status") == "PAUSED", "This flow only creates paused campaigns.")
    text(c.get("name"), 128, "campaign name")
    # Round 47: a budget is a daily amount or a total campaign amount, both a
    # positive amount in micros. There is no ceiling anymore; the amount is
    # checked for being a real positive integer, and Google is the authority
    # at validateOnly. A total budget needs a start and end date (checked with
    # the dates below).
    need(c.get("budgetType") in ("DAILY", "TOTAL"), "Choose a daily or total budget.")
    amount = c.get("budgetMicros")
    need(isinstance(amount, str) and re.fullmatch(r"[0-9]{1,19}", amount), "Invalid budget micros.")
    need(0 < int(amount) <= 2**63-1, "Budget must be a positive amount.")
    # Round 47: conversion actions are account default (the account's primary
    # goals) or a chosen set of one or more actions, resolved against the
    # freshly read context, exactly as Performance Max does.
    by_id = {g["id"]: g for g in context.get("goals", [])}
    need(c.get("goalMode") in ("ACCOUNT_DEFAULT", "SELECTED_ACTIONS"),
         "Choose account goals or specific conversion actions.")
    if c["goalMode"] == "SELECTED_ACTIONS":
        ids = c.get("conversionActionIds")
        need(isinstance(ids, list) and 1 <= len(ids) <= 100, "Select 1 to 100 conversion actions.")
        need(len(set(ids)) == len(ids), "A conversion action is selected twice.")
        chosen = [by_id.get(i) for i in ids]
        need(all(g is not None and g.get("enabled") is not False for g in chosen),
             "A selected conversion action is not in the account. Refresh and select again.")
    else:
        need(not c.get("conversionActionIds"), "Account default mode cannot also select actions.")
        chosen = [g for g in context.get("goals", []) if g.get("primary")]
        need(bool(chosen), "This account has no primary conversion goals. Select specific actions instead.")
    # 2026-09-14 (Jefe): nine strategies now, not two, and the list lives in
    # one place so the validator and the compiler can never drift apart.
    try:
        import studio_host as _sh
    except ImportError:  # pragma: no cover - repo layout
        from portal import studio_host as _sh
    _spec = _sh.BIDDING_STRATEGIES.get(c.get("bidding") or "")
    need(_spec is not None, "Unsupported bidding strategy.")
    need(not _spec["needs_value"] or any(g.get("hasValue") for g in chosen),
         "Value bidding needs at least one conversion action that records a value. "
         "An action whose revenue arrives with each conversion counts; one with "
         "neither recorded value nor a default value does not.")
    if _spec["target"]:
        need(str(c.get(_spec["target"]) or "").strip() != ""
             or _spec["target"] == "cpcCeiling",
             f"{_spec['label']} needs its target value.")
    try:
        start = date.fromisoformat(c["startDate"])
        end = date.fromisoformat(c["endDate"]) if c.get("endDate") else None
        today = date.fromisoformat(context["accountToday"])
    except (KeyError, TypeError, ValueError):
        raise InvalidPlan("Invalid campaign date or account timezone context.") from None
    need(start >= today and (end is None or end >= start), "Campaign dates are in the past or reversed.")
    need(c["budgetType"] != "TOTAL" or end is not None,
         "A total campaign budget needs a start and an end date.")
    need(c.get("languageId") in {x["id"] for x in context.get("languages", [])}, "Unknown languageId.")
    # Round 42: locations are the rich geo shape (ids or full resource
    # names, from presets and the live search), the same as every other
    # builder. A geo target constant is global, so ids are not checked
    # against the account catalog; they are checked for shape, and Google
    # is the authority at validateOnly.
    locs = c.get("locations") or []
    excl = c.get("excludedLocations") or []
    prox = c.get("proximities") or []
    need(isinstance(locs, list) and isinstance(excl, list) and isinstance(prox, list),
         "Invalid location targeting.")
    _geo_id = re.compile(r"^(geoTargetConstants/)?[0-9]{1,15}$")
    for x in list(locs) + list(excl):
        need(isinstance(x, str) and bool(_geo_id.match(x)), "Invalid location id.")
    need(c.get("geoTargetType") in ("PRESENCE", "PRESENCE_OR_INTEREST"),
         "Unsupported location mode.")
    need(bool(c.get("allCountries")) or bool(locs) or bool(prox),
         "Choose a location or radius, or All countries and territories.")
    need(type(c.get("urlExpansion")) is bool, "Invalid URL expansion setting.")
    url = c.get("finalUrl")
    try:
        parsed = urlsplit(url)
        need(isinstance(url, str) and len(url) <= 2048 and parsed.scheme == "https"
             and bool(parsed.hostname) and not parsed.username and not parsed.password,
             "Invalid HTTPS landing URL.")
    except (TypeError, ValueError):
        raise InvalidPlan("Invalid landing URL.") from None
    def keyword(k, label):
        need(isinstance(k, dict), f"Invalid {label}.")
        text(k.get("text"), 80, label)
        need(k.get("matchType") in ("EXACT", "PHRASE", "BROAD"), "Invalid match type.")

    if c["type"] == "SEARCH":
        need(c["urlExpansion"] is False, "URL expansion is only available in PMax.")
        # Round 45: a Search campaign carries one or more ad groups, each with
        # its own responsive search ad copy and keywords. The legacy single
        # "group" is gone from the Search plan; PMax still uses it below.
        groups = plan.get("groups")
        need(isinstance(groups, list) and 1 <= len(groups) <= MAX_AD_GROUPS,
             "Invalid ad group count.")
        names = set()
        for g in groups:
            need(isinstance(g, dict), "Missing ad group.")
            text(g.get("name"), 128, "ad group name")
            need(g["name"].casefold() not in names, "Duplicate ad group name.")
            names.add(g["name"].casefold())
            copy(g.get("headlines"), 3, 15, 30, "headline")
            copy(g.get("descriptions"), 2, 4, 90, "description")
            keywords = g.get("keywords")
            need(isinstance(keywords, list) and 1 <= len(keywords) <= 1000,
                 "Invalid keyword count.")
            for k in keywords:
                keyword(k, "keyword")
        negatives = c.get("negativeKeywords") or []
        need(isinstance(negatives, list) and len(negatives) <= 500,
             "Invalid negative keyword count.")
        for k in negatives:
            keyword(k, "negative keyword")
        need(c.get("negativeMatch") in (None, "EXACT", "PHRASE", "BROAD"),
             "Invalid negative match type.")
    else:
        g = plan.get("group")
        need(isinstance(g, dict), "Missing group.")
        text(g.get("name"), 128, "group name")
        copy(g.get("headlines"), 3, 15, 30, "headline")
        copy(g.get("descriptions"), 2, 5, 90, "description")
        text(g.get("businessName"), 25, "business name")
        copy(g.get("longHeadlines"), 1, 5, 90, "long headline")
        themes = g.get("searchThemes", [])
        need(isinstance(themes, list) and len(themes) <= 50, "Invalid search theme count.")
        for theme in themes:
            text(theme, 80, "search theme")
        assets = g.get("assets")
        need(isinstance(assets, list), "Missing image assets.")
        counts = {"MARKETING_IMAGE": 0, "SQUARE_MARKETING_IMAGE": 0, "LOGO": 0}
        rules = {"MARKETING_IMAGE": (600, 314, 1.91), "SQUARE_MARKETING_IMAGE": (300, 300, 1), "LOGO": (128, 128, 1)}
        seen = set()
        for asset in assets:
            need(isinstance(asset, dict) and isinstance(asset.get("id"), str), "Invalid image.")
            # Trust the server registry, never dimensions/resource names from JSON.
            stored = context.get("assets", {}).get(asset["id"])
            need(stored is not None and stored.get("customerId") == context["customerId"]
                 and stored.get("clientSlug") == context["slug"], "Asset is missing or belongs to another account.")
            role = asset.get("role")
            need(role in rules and asset["id"] not in seen, "Invalid or duplicate asset role.")
            seen.add(asset["id"])
            width, height, ratio = rules[role]
            sw, sh = stored.get("width", 0), stored.get("height", 0)
            need(all(type(n) in (int, float) and math.isfinite(n) for n in (sw, sh)), "Invalid image dimensions.")
            need(sw >= width and sh >= height and abs(sw/sh-ratio) <= .025, "Image size or crop does not fit its role.")
            need(stored.get("mime") in ("image/jpeg", "image/png") and 0 < stored.get("bytes", 0) <= 5120*1024, "Invalid image encoding or size.")
            need(asset.get("resourceName") in (None, stored.get("resourceName")), "Forged asset resource name.")
            counts[role] += 1
        need(all(1 <= value <= (5 if role == "LOGO" else 20) for role, value in counts.items()), "Required image roles missing or exceeded.")
    return plan


# Round 769: the writers' own refusals, by the module and class that raise
# them (this module imports no writer). A guard's refusal is a 409, as on the
# collector's build route; a refusal from Google or from the builder is a 502.
# A lost answer is not here: the host answers that itself and keeps the lock.
WRITER_REFUSALS = {("guards", "WriteRefused"): 409, ("search", "SearchError"): 502,
                   ("pmax", "PmaxError"): 502,
                   # Round 772 (the round 769 review, note 1): an image or video
                   # Google refused, or a client with no account on record.
                   ("gads_assets", "AssetError"): 502}
REFUSAL_LIMIT = 800

# Round 772 (the round 769 review, note 1): a sign in that fails before
# anything is sent. Said in a fixed sentence, never Google's own words for the
# token or the record's column names. Matched by the module and class name of
# src/auth.py, as above.
SIGN_IN_REFUSALS = {
    "GoogleSignInFailed": (502, "Google did not accept the saved Google Ads sign in this client uses, so the "
                                "campaign was not created. Reconnect Google Ads in Connections, then publish again."),
    "UnresolvedIdentityError": (409, "This client's Google Ads connection does not say how the account is "
                                     "reached, so the campaign was not created. Reconnect Google Ads for this "
                                     "client in Connections, then publish again."),
}


def writer_refusal(exc):
    """(sentence, status) when exc is a writer's definite refusal, else None.

    The sentence is the one the host stored on the publish claim: the same
    text cut at the same length, with control characters made spaces. An
    outcome of "unknown" is never a refusal.
    """
    if getattr(exc, "outcome", "") == "unknown":
        return None
    for cls in type(exc).__mro__:
        module = str(getattr(cls, "__module__", "") or "")
        if (module in ("auth", "src.auth") or module.endswith(".src.auth")) and cls.__name__ in SIGN_IN_REFUSALS:
            status, sentence = SIGN_IN_REFUSALS[cls.__name__]
            return sentence, status
        if not (module == "write" or ".write." in "." + module):
            continue
        status = WRITER_REFUSALS.get((module.rsplit(".", 1)[-1], cls.__name__))
        if status:
            # Round 772: the plain sentence when the refusal carries one (a
            # switch that is off); the technical reason stays in the log.
            plain = getattr(exc, "plain", None)
            said = plain if isinstance(plain, str) and plain.strip() else str(exc)
            text = "".join(ch if ch.isprintable() else " " for ch in said[:REFUSAL_LIMIT])
            text = " ".join(text.split())
            return (text or "The campaign was refused and the writer gave no reason."), status
    return None


def make_blueprint(host):
    """Host object methods are mandatory; no permissive defaults.

    All routes require a signed-in authorized identity, including reads.
    A reporting share link is not sufficient authorization.
    """
    from flask import Blueprint, jsonify, request
    from werkzeug.exceptions import BadRequest
    bp = Blueprint("google_studio", __name__)

    def identity(slug, write=False):
        actor = host.authorize(slug, write=write)
        if write:
            host.verify_csrf(request)
        return actor

    def body():
        value = request.get_json()
        if not isinstance(value, dict):
            raise BadRequest("JSON object required.")
        return value

    @bp.errorhandler(InvalidPlan)
    def invalid(error):
        return jsonify(message=str(error)), 400

    @bp.route("/<slug>/studio/draft", methods=["GET", "POST"])
    def draft(slug):
        actor = identity(slug, request.method == "POST")
        if request.method == "GET":
            return jsonify(host.load_draft(slug, actor))
        host.save_draft(slug, actor, body())
        return jsonify(saved=True)

    @bp.route("/<slug>/studio/media", methods=["GET", "POST"])
    def media(slug):
        actor = identity(slug, request.method == "POST")
        if request.method == "GET":
            return jsonify(host.list_media(slug, actor))
        file = request.files.get("file")
        role = request.form.get("role")
        if file is None or role not in ("MARKETING_IMAGE", "SQUARE_MARKETING_IMAGE", "LOGO"):
            raise InvalidPlan("Image and role are required.")
        # Host decodes bytes, checks actual image format/limits, generates the ID,
        # stores privately and returns an authorized preview URL. Never trusts MIME.
        return jsonify(host.save_media(slug, actor, file, role)), 201

    @bp.delete("/<slug>/studio/media/<asset_id>")
    def remove_media(slug, asset_id):
        actor = identity(slug, True)
        host.remove_media(slug, actor, asset_id)
        return "", 204

    @bp.post("/<slug>/studio/validate")
    def validate(slug):
        actor = identity(slug, True)
        context = host.context(slug, actor)
        plan = validate_plan(body(), context)
        # prepare_and_validate must resolve all goal, asset and targeting fields,
        # call Google validate_only, then persist a digest bound approval token.
        return jsonify(host.prepare_and_validate(slug, actor, plan, context))

    @bp.post("/<slug>/studio/manage/<view>")
    def manage_view(slug, view):
        # A live account read. Writer authorization gates it the same as the
        # rest of the studio: these reports show the client's own account data.
        actor = identity(slug, True)
        return jsonify(host.manage_view(slug, actor, view, body()))

    @bp.get("/<slug>/studio/manage-meta")
    def manage_meta(slug):
        actor = identity(slug, False)
        return jsonify(host.manage_meta(slug, actor))

    @bp.get("/<slug>/studio/manage-list/<list_id>")
    def manage_list(slug, list_id):
        actor = identity(slug, False)
        try: import manage_actions
        except ImportError: from portal import manage_actions
        return jsonify(manage_actions.details(host, slug, actor, list_id))

    @bp.route("/<slug>/studio/manage-queue", methods=["GET", "POST"])
    def manage_queue(slug):
        actor = identity(slug, request.method == "POST")
        try: import manage_actions
        except ImportError: from portal import manage_actions
        return jsonify(manage_actions.review_queue(host, slug, actor, body() if request.method == "POST" else None))

    @bp.post("/<slug>/studio/manage-change")
    def manage_change(slug):
        actor = identity(slug, True)
        try: import manage_actions
        except ImportError: from portal import manage_actions
        value = body()
        # Round 1044: an approval from the ad copy review is applied there.
        manage_actions.refuse_copy_review(host, slug, value)
        return jsonify(manage_actions.change(host, slug, actor, value))

    @bp.post("/<slug>/studio/reach-evidence")
    def reach_evidence(slug):
        # A read, but a POST: the row identity belongs in a body rather than in
        # a query string, and this must not be cached by anything between here
        # and the browser.
        actor = identity(slug, True)
        return jsonify(host.reach_evidence(slug, actor, body()))

    @bp.post("/<slug>/studio/manage-columns")
    def manage_columns(slug):
        actor = identity(slug, True)
        v = body()
        return jsonify(host.save_manage_columns(
            slug, actor, str(v.get("view") or ""),
            v.get("columns"),
            save_as=str(v.get("saveAs") or "") if "saveAs" in v else None,
            delete_set=str(v.get("deleteSet") or ""),
            if_version=v.get("ifVersion")))

    @bp.post("/<slug>/studio/conversion-action")
    def conversion_action(slug):
        # Writer authorization plus CSRF, same as validate and publish: a
        # validateOnly send still reaches Google, and a create writes. The
        # host runs the release gate (validateOnly) and refuses the real
        # create unless the service switch and the client opt-in both allow it.
        actor = identity(slug, True)
        return jsonify(host.create_conversion_action(slug, actor, body()))

    @bp.post("/<slug>/studio/publish")
    def publish(slug):
        actor = identity(slug, True)
        value = body()
        for field in ("token", "draftId", "idempotencyKey"):
            if not isinstance(value.get(field), str) or not value[field]:
                raise InvalidPlan(f"Missing {field}.")
        if type(value.get("revision")) is not int or value["revision"] < 1:
            raise InvalidPlan("Invalid revision.")
        # Host transaction claims idempotency key, rechecks authorization/ceilings,
        # resolves immutable approval token, then invokes existing write executor.
        # Never accept an operation array or client supplied status here.
        try:
            return jsonify(host.publish_approved(slug, actor, value))
        except Exception as exc:  # noqa: BLE001 - only a writer's refusal is answered here
            answer = writer_refusal(exc)
            if answer is None:
                raise
            # Round 769 (the round 766 review, note 1): the host has already
            # recorded this sentence on the claim and released the lock. The
            # person gets the same sentence now, not "Request failed (500)".
            message, status = answer
            return jsonify(message=message, outcome="refused"), status

    # Round 75: the negative keyword editor on the Optimization tab. Its
    # routes live under the same /c blueprint so they inherit the studio's
    # authorization and CSRF, and every application goes through the existing
    # manage-change approval rather than a write path of its own.
    try:
        from .negative_review import make_blueprint as _negative_blueprint
    except ImportError:
        from negative_review import make_blueprint as _negative_blueprint
    bp.register_blueprint(_negative_blueprint(host))
    # Round 76: the analysis job behind the Why column and the copy workspace.
    try:
        from .optimization_jobs import make_blueprint as _jobs_blueprint
    except ImportError:
        from optimization_jobs import make_blueprint as _jobs_blueprint
    bp.register_blueprint(_jobs_blueprint(host))
    return bp
