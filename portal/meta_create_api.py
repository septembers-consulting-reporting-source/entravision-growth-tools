"""Meta Create campaign, the owner and admin routes (round 398, decisions
Oct 17 2026 section 9, Meta round C2). Dry run only: nothing is created.

  GET  /c/<slug>/meta/create           round 401, the page (static/meta-create.js)
  GET  /c/<slug>/meta/create/context   what the page needs before anything
       is chosen: whether this sign in may create here, the account's
       currency and minimum daily budget, whether it is the test client
  POST /c/<slug>/meta/create/prepare   the create rules (meta_create.check)
       on fresh reads, the ownership reads (meta_create_reads), Meta's own
       validate_only on the campaign, then the plan is stored under a nonce
       with its digest. Nothing is sent: there is no send route until round D,
       which will build the ad set and ads after the campaign exists.
  POST /c/<slug>/meta/create/send and /settle   round 400, in
       meta_create_send: off unless the client setting meta_create_send is on.

Rules shared with the rest of Meta: write enabled for the service and the
client, the account fence (accounts.write_refusal), no sample clients, the
CSRF check, owners and admins only (never managers, never a client's own
sign in), Cache-Control private no-store.
"""
import json
import secrets
import time

try:
    from . import meta_create as C, meta_create_reads as R, meta_create_send as S, meta_manage as core, meta_manage_api as api, studio_host as sh
except ImportError:
    import meta_create as C, meta_create_reads as R, meta_create_send as S, meta_manage as core, meta_manage_api as api, studio_host as sh

ONLY_OWNER_ADMIN = "Only an owner or admin can create a Meta campaign."
NOT_SENT = ("Checked with Meta. Nothing was created: creating is switched off for this client. "
            "When it is on, everything is created paused and you turn it on in Meta Ads Manager.")
PLAN_TTL = 600
SEND_READY = ("Checked with Meta. Nothing is created until you send it, within ten minutes. "
              "Everything is created paused and you turn it on in Meta Ads Manager.")
VALIDATE_UNCONFIRMED = "Meta did not explicitly confirm the campaign is valid. Nothing was created."


BODY_MAX = 30000


class Forbidden(ValueError):
    pass


class Refused(ValueError):
    """Meta answered and refused; its words are in the message."""


def reader(graph):
    """(get, debug) over the shared Graph client: reads only."""
    def get(path, params):
        return graph("GET", path, params)

    def debug():
        return graph("GET", "debug_token", {"input_token": graph.token})
    return get, debug


def install(app, host, shell, owner_admin):
    from flask import Blueprint, jsonify, request
    bp = Blueprint("meta_create", __name__)

    def authorized(slug, write=False):
        actor = host.authorize(slug, write=write)
        if write:
            host.verify_csrf(request)
        c = host._client_row(slug)
        if not c:
            raise ValueError("Client not found.")
        if not owner_admin(slug, actor):   # review R398-3: before anything else about the client
            raise Forbidden(ONLY_OWNER_ADMIN)
        if any(sh._truthy(c.get(k)) for k in ("sample", "sample_mode")):
            raise ValueError("Use the offline preview for sample accounts.")
        from src import accounts
        why = accounts.write_refusal(c, "meta")
        if why:
            raise ValueError(why)
        if not str(c.get("meta_ad_account_id") or "").strip():
            raise ValueError("This client has no Meta ad account connected.")
        acct = core.account(c)
        return actor, c, acct, api.Graph(c)

    def collection(slug):
        return sh._db().collection("clients").document(slug).collection("meta_create_plans")

    @bp.errorhandler(Forbidden)
    def forbidden(e):
        return jsonify(state="refused", error=str(e)), 403

    @bp.errorhandler(Refused)
    def refused(e):
        return jsonify(state="refused", error=str(e)), 400

    @bp.errorhandler(ValueError)
    def bad(e):
        return jsonify(state="unavailable", error=str(e)), 503 if isinstance(e, core.Unavailable) else 400

    @bp.after_request
    def private(response):
        response.headers["Cache-Control"] = "private, no-store"
        return response

    def read_context(c, acct, graph):
        get, debug = reader(graph)
        ctx = R.context(get, debug, acct)
        ctx["testClient"] = sh._truthy(c.get(core.TEST_FLAG))
        return ctx

    @bp.get("/c/<slug>/meta/create")
    def page(slug):
        """Round 401 (Meta round E): the Create campaign page. Owners and
        admins get the form; anyone else is told who can create. No Meta call
        on the page's own request: the script reads the context after paint."""
        import html as _html
        actor = host.authorize(slug)
        c = host._client_row(slug)
        if not c:
            from flask import abort
            abort(404)
        name = str(c.get("client_name") or slug)
        if not owner_admin(slug, actor):
            body = ("<div class='gx'><div class='card mc-card' role='note'><h1>Create campaign</h1><p>"
                    + _html.escape(ONLY_OWNER_ADMIN) + "</p></div></div>")
        else:
            cfg = _html.escape(json.dumps({"slug": slug, "csrf": host.csrf_token(slug, actor), "name": name,
                                           "account": str(c.get("meta_ad_account_id") or "")}), quote=True)
            body = '<div class="gx"><div id="meta-create" data-config="' + cfg + '"></div></div>'
        out = shell(name, body, title="Create campaign · Meta Ads · " + name)
        from flask import make_response
        resp = make_response(out)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.get("/c/<slug>/meta/create/context")
    def context(slug):
        actor, c, acct, graph = authorized(slug)
        ctx = read_context(c, acct, graph)
        return jsonify(state="ok", sendOn=S.send_on(c), **ctx)

    @bp.post("/c/<slug>/meta/create/prepare")
    def prepare(slug):
        actor, c, acct, graph = authorized(slug, True)
        api.gate(c)
        # review S398-O1: read at most the limit, with or without a length header
        raw = request.stream.read(BODY_MAX + 1)
        if len(raw) > BODY_MAX:
            raise ValueError("Request too large.")
        try:
            ask = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            ask = None
        if not isinstance(ask, dict):
            raise ValueError("JSON object required.")
        ctx = read_context(c, acct, graph)
        if ctx["permission"]:
            raise ValueError(ctx["permission"])
        when = ask.get("start_time")
        if when is not None:
            parsed = core._when(when)
            if parsed is None:
                raise ValueError("The start time must be a time with its time zone.")
            ask = dict(ask, start_time=parsed)
        if ask.get("end_time") is not None:
            parsed = core._when(ask["end_time"])
            if parsed is None:
                raise ValueError("The end time must be a time with its time zone.")
            ask = dict(ask, end_time=parsed)
        run_id = secrets.token_hex(5)
        plan = C.check(ask, account_id=acct, min_daily_budget=ctx["min_daily_budget"], run_id=run_id,
                       now=api._now(), test_client=ctx["testClient"])
        get, _debug = reader(graph)
        R.ownership(plan, get)
        first = C.operations(plan)[0]
        try:
            answer = graph("POST", first["path"], dict(first["body"], execution_options=["validate_only"]))
        except api.MetaRefused as e:   # review R398-1: Meta's own words, as a refusal
            raise Refused("Meta refused this campaign: " + e.sentence.rstrip(".") + ". Nothing was created.") from None
        if not isinstance(answer, dict) or answer.get("success") is not True:
            raise core.Unavailable(VALIDATE_UNCONFIRMED)
        nonce = secrets.token_urlsafe(24)
        lines = C.preview(plan, currency=ctx["currency"], decimals=ctx["decimals"])
        try:
            collection(slug).document(nonce).create(dict(actor=actor, account=acct, created=time.time(), state="validated",
                                                          plan=plan, digest=plan["digest"], currency=ctx["currency"],
                                                          decimals=ctx["decimals"], kind="meta_create"))
        except Exception:   # review R398-2: a JSON answer, never an HTML 500
            raise core.Unavailable("The checked plan could not be saved. Nothing was created. Try again.") from None
        return jsonify(state="validated", planId=nonce, preview=lines, sendOn=S.send_on(c), expiresIn=PLAN_TTL,
                       metaValidateOk=True, note=SEND_READY if S.send_on(c) else NOT_SENT)

    S.routes(bp, authorized, collection, host)   # round 400: send and settle
    app.register_blueprint(bp)
