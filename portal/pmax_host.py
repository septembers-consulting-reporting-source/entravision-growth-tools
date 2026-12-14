"""The v2 Performance Max host: context, validation, approval, publish.

Round 34. The compiler (pmax_plan) turns a draft into operations and the
executor (src.write.pmax_v2) sends them. This is everything in between:
the server owned facts the compiler judges against, the approval that
binds a person to an exact campaign, and the publish that refuses if the
world moved underneath it.

## Why the context is assembled here and never accepted from a browser

`compile_plan` resolves every resource name out of a catalog. That is
only worth anything if the catalogs came from Google rather than from the
form. So the browser sends opaque ids and this module does the reading,
on every validation, freshly. A context posted in a request body would
let a caller supply their own asset library.

## What an approval actually binds

The existing Search approval binds four facts: account, currency,
ceiling, and each goal with its primacy. That is not enough for a v2
campaign, which also depends on which account owns the conversions, which
goal mode was chosen, which specific actions, which standard goals were
disabled, which assets and audiences were selected, which merchant link,
and which API version compiled it. All of those are in the seed now,
because a fact an approval does not cover is a fact that can change
between approval and publish without anybody being told.

On top of the seed, the operations themselves are hashed. The seed
catches the account moving; the hash catches the campaign moving. Publish
recompiles from fresh reads and refuses on either.

## The evidence floor for value bidding

`valueVerified` is True only for conversion actions the host can show
evidence for, and absent otherwise. It is never inferred from a positive
default conversion value, because a default says what Google uses when no
value arrives, not whether one does. Until a reviewed tracking
configuration exists for a client, value bidding is refused rather than
guessed at.
"""
import datetime as _dt
import hashlib
import json
import re
import secrets
import uuid
import time

APPROVALS = "pmax_v2_approvals"
DRAFTS = "pmax_v2_drafts"
APPROVAL_TTL_SECONDS = 30 * 60
CATALOGS = ("assets", "textAssets", "audiences", "userLists", "merchants",
            "conversionActions", "standardGoals", "locations", "languages")


class Denied(Exception):
    """A refusal with an HTTP status and something a person can act on."""

    def __init__(self, status, message, link=""):
        super().__init__(message)
        self.status = status
        self.message = message
        # Round 563 (review R557-N2): where a person settles a lost create
        # (/c/<slug>/lost/<run id>), when there is one.
        self.link = link


# Round 552: the notes of audience creates whose answer was lost.
LOST_AUDIENCES = "pmax_audience_lost"


def _want_key(want) -> str:
    """Round 557 (Codex C552-1): a fingerprint of what one create asked
    for (its audience segments or custom audience members), kept with its
    run id, so an earlier lost try is settled only by evidence of its own
    content."""
    items = sorted(json.dumps([str(x) for x in t]) for t in (want or ()))
    # Review R557-N4: versioned, so a change to how content is read makes
    # old fingerprints fail safe (unresolved), never match by accident.
    return "v1:" + hashlib.sha256("\n".join(items).encode()).hexdigest()[:32]


# Round 563: the audience creates whose lost answers keep a note.
AUDIENCE_ACTIONS = ("pmax_audience_from_list", "pmax_custom_audience", "pmax_audience_from_custom")


def lost_note_ref(db, slug, action, customer_id, name):
    key = hashlib.sha256(f"{slug}|{action}|{customer_id}|{name}".encode()).hexdigest()[:40]
    return db.collection(LOST_AUDIENCES).document(key)


def forget_lost_try(db, slug, rows, run_id, present=False) -> int:
    """Round 563 (review R557-N2): a person answered a lost audience create
    on its check page (there or not there, lost_answers.answer), so the run
    leaves the note of every audience create it left UNKNOWN. Without this a
    try that asked for other content stayed in the note for good (one extra
    account read on every later create of that name), and a later read back
    could write a second closing row beside the person's. The note's name is
    the one the UNKNOWN row recorded. Best effort, one atomic remove per
    note (round 562); returns how many notes were changed.

    Review B563-1: when the person saw it there (present), the note keeps
    read_first, so every later create of this name still reads the account
    first and adopts the audience (ALREADY_THERE) instead of sending a
    duplicate Google refuses. "Not there" leaves nothing to read."""
    from google.cloud import firestore
    from google.cloud.firestore_v1.field_path import FieldPath
    done, seen = 0, set()
    for row in rows or []:
        if (str(row.get("run_id") or "") != run_id or str(row.get("status") or "") != "UNKNOWN"
                or str(row.get("action") or "") not in AUDIENCE_ACTIONS):
            continue
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        name = str((payload or {}).get("name") or "") if isinstance(payload, dict) else ""
        key = (str(row.get("action")), str(row.get("customer_id") or ""), name)
        if not name or key in seen:
            continue
        seen.add(key)
        try:
            change = {"runs": firestore.ArrayRemove([run_id]), "answered_at": time.time(),
                      FieldPath("wants", run_id).to_api_repr(): firestore.DELETE_FIELD}
            if present:
                change["read_first"] = True
            lost_note_ref(db, slug, *key).update(change)
            done += 1
        except Exception:  # noqa: BLE001 - no note (it was settled), or the store is down
            pass
    return done


class _Lost(list):
    """The run ids of a lost create's note, with each run's fingerprint
    (wants). A run noted before round 557 has none, so no account read can
    ever prove what it asked for: it stays unresolved."""

    def __init__(self, runs=(), wants=None):
        super().__init__(runs)
        self.wants = dict(wants or {})


def _wants_of(lost) -> dict:
    return dict(getattr(lost, "wants", None) or {})
# Round 552: what a person reads when a read back settles an audience create.
ALREADY_THERE = ("This audience was already in the account (an earlier try "
                 "created it), so nothing was sent.")
READ_BACK_FOUND = ("Google's answer was lost, so the account was read back: "
                   "the audience is there, and nothing was created twice.")
LOST_NOT_YET = ("Google's answer was lost, and the account does not show the "
                "audience yet. Try again in a few minutes: the next try checks "
                "the account first, so it never creates a second one.")
LOST_UNREAD = ("Google's answer was lost, and the account could not be read "
               "to check it. Try again in a few minutes: the next try checks "
               "the account first, so it never creates a second one.")
LOST_TAKEN = ("Google's answer was lost, and the account shows a different "
              "audience under this name, so this one could not be confirmed. "
              "Check the audiences in the account before trying again.")


def _where_to_answer(slug: str, run_id: str) -> str:
    """Round 563: the check page of a lost create, "" when it cannot be
    named (the page takes run ids of 4 to 120 letters, digits and _)."""
    try:
        import lost_answers as _lost
    except ImportError:  # pragma: no cover - package layout
        from portal import lost_answers as _lost
    if not re.fullmatch(r"[A-Za-z0-9_]{4,120}", str(run_id or "")):
        return ""
    return _lost.where_to_answer(slug, run_id)


def _made_by(client: dict) -> str:
    """"Created by <maker>", or just "Created" when the maker is unknown.
    Round 120: a white label agency's audiences carry its name, never ours."""
    from src import branding
    who = branding.for_client(client)
    return f"Created by {who}" if who else "Created"


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class PmaxHost:
    """Bound to the app module so it borrows the host's own reads, auth,
    client rows and audit rather than opening a second way in."""

    def __init__(self, host):
        self.host = host

    # ------------------------------------------------------------ reading

    def _modules(self):
        try:
            import pmax_plan, pmax_catalogs
        except ImportError:
            from portal import pmax_plan, pmax_catalogs
        return pmax_plan, pmax_catalogs

    def _studio(self):
        try:
            import studio_host
        except ImportError:
            from portal import studio_host
        return studio_host

    def _db(self):
        from src import store
        return store.db()

    def _client(self, slug):
        # Round 36: this read studio_host._client_row, which does not exist
        # (the reader is a callable handed to StudioHost by app.py). Every
        # live context read would have raised AttributeError, so the popup
        # would have said "could not start: HTTP 500" the first time anybody
        # chose Performance Max. No test instantiated the host, so nothing
        # caught it; one now does.
        client = self.host._client_row(slug)  # noqa: SLF001 - one client reader
        if not client:
            raise Denied(404, "This client is not on record.")
        return client

    def _apply_evidence(self, client, actions, standard):
        """Goal evidence, applied in exactly one place.

        2026-09-14, live: there were two call sites for this, and the round 67
        fix went into the one used after creating a conversion action rather
        than the one that builds the context the builder actually reads. The
        result looked identical to the bug it was meant to fix: Search saw
        three actions with recorded revenue and Performance Max saw none.

        Two copies of a rule is one copy too many. Both paths come through
        here now, so a third caller cannot quietly diverge either."""
        _plan, catalogs = self._modules()
        if actions.get("state") != "complete" or standard.get("state") != "complete":
            return actions
        try:
            return catalogs.apply_goal_evidence(
                actions, standard, self._verified_value_ids(client),
                self._recorded_value_ids(client))
        except catalogs.CatalogUnavailable as exc:
            return {"state": "unavailable", "items": [], "error": str(exc)}

    def _conversion_catalog(self, client, customer_id, slug):
        """The conversionActions catalog with goal evidence applied, exactly
        as context() builds it. Used to hand the builder a fresh list after a
        new conversion action is created."""
        actions = self._catalog(client, customer_id, "conversionActions", slug)
        standard = self._catalog(client, customer_id, "standardGoals", slug)
        return self._apply_evidence(client, actions, standard)

    def create_conversion_action(self, slug, actor, payload) -> dict:
        """Round 48 (Jefe): create a conversion action from the PMax builder.

        Same two phases as the campaign publish path and the Search builder's
        conversion creator: a validateOnly send every time, and a real create
        only when the caller confirms and both write switches allow it. On
        success the refreshed conversionActions catalog comes back so the goal
        step shows the new action without a reload.
        """
        from src import config
        from src.write import conversion_actions

        client = self._client(slug)
        customer_id = re.sub(r"\D", "", str(client.get("gads_customer_id") or ""))
        if not re.fullmatch(r"\d{10}", customer_id):
            raise Denied(409, "Connect the client's Google Ads account first.")

        payload = payload or {}
        kwargs = dict(
            name=payload.get("name"),
            action_type=payload.get("type"),
            category=payload.get("category") or "DEFAULT",
            counting_type=payload.get("countingType") or "ONE_PER_CLICK",
            view_through_days=int(payload.get("viewThroughDays") or 30),
        )
        raw_value = str(payload.get("defaultValue") or "").strip()
        if raw_value:
            kwargs["default_value"] = raw_value
            kwargs["always_use_default"] = bool(payload.get("alwaysUseDefault"))

        run_id = f"convaction-{secrets.token_urlsafe(6)}"
        try:
            conversion_actions.create(client, run_id=run_id, actor=actor,
                                      dry_run=False, validate_only=True, **kwargs)
        except conversion_actions.ConversionActionError as exc:
            return {"ok": False, "stage": "validate", "message": str(exc)}

        def _truthy(v):
            return str(v or "").strip().lower() in {"true", "yes", "y", "1"}

        if not bool(payload.get("confirm")):
            return {"ok": True, "stage": "validated", "message": (
                "Google validated this conversion action. Nothing was created. "
                "Confirm to create it.")}
        if not config.WRITE_ENABLED:
            return {"ok": False, "stage": "blocked", "message": (
                "Google validated it, but creating is switched off service "
                "wide while the write path is in its review week.")}
        if not _truthy(client.get("write_enabled")):
            return {"ok": False, "stage": "blocked", "message": (
                "Google validated it, but this client is not opted into "
                "writing. Reporting access never grants write access.")}

        try:
            result = conversion_actions.create(
                client, run_id=run_id, actor=actor,
                dry_run=False, validate_only=False, **kwargs)
        except conversion_actions.ConversionActionUnknown as exc:
            # Round 813 (review note N813-1): the answer was lost; the action may exist.
            return {"ok": False, "stage": "unknown", "message": str(exc)}
        except conversion_actions.ConversionActionError as exc:
            return {"ok": False, "stage": "create", "message": str(exc)}

        names = result.get("resource_names") or []
        return {"ok": True, "stage": "created",
                "resourceName": names[0] if names else "",
                "message": f"Created conversion action \"{kwargs['name']}\".",
                "conversionActions": self._conversion_catalog(
                    client, customer_id, slug)}

    def _catalog(self, client, customer_id, name, slug, where=None):
        """One catalog, or a named reason it is unavailable.

        Returns the shape the compiler reads: state complete with items,
        or state unavailable with the cause. Never an empty list standing
        in for a failed read."""
        from src import auth, config
        import requests
        _plan, catalogs = self._modules()
        base = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
                f"/customers/{customer_id}")
        headers = auth.google_ads_headers(client)

        def post(url, json=None, timeout=None):
            return requests.post(url, json=json, headers=headers,
                                 timeout=timeout or (4, 20))
        try:
            raw = catalogs.read_catalog(post, base, name, where=where)
            return catalogs.normalize(name, raw, client_slug=slug,
                                      customer_id=customer_id)
        except catalogs.CatalogUnavailable as exc:
            return {"state": "unavailable", "items": [], "error": str(exc)}

    def context(self, slug, actor) -> dict:
        """Everything the compiler judges against, read now.

        A catalog that fails does not fail the whole context: the builder
        renders that section as unavailable with its cause and everything
        else still works. What it must never do is render as empty."""
        from src import config
        studio = self._studio()
        plan_mod, catalogs = self._modules()
        client = self._client(slug)
        # The Search studio already reads currency, timezone, the account
        # day, the ceiling, locations and languages. Borrowing it means one
        # reader for the facts both builders share, so they cannot disagree
        # about what day it is in the account.
        try:
            base = self.host._studio.context(slug, actor)  # noqa: SLF001
        except studio.StudioDenied as exc:
            raise Denied(exc.status, str(exc)) from None
        customer_id = str(base["customerId"])
        # 2026-09-14, from the audit: every builder took between five and
        # seven seconds to mount, and it was never the builder. Nine account
        # catalogs were read one after another, each waiting on the last,
        # against an account that answers each one in well under a second.
        # They do not depend on each other, so there was never a reason to
        # queue them.
        #
        # Threads rather than async because the read underneath is a blocking
        # requests call, and a thread per catalog for nine catalogs is
        # nothing. Each result still carries its own state and its own cause,
        # so one catalog failing still fails only itself, exactly as before.
        # Order is preserved by building the dict from CATALOGS afterwards,
        # not from whichever thread finishes first.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(CATALOGS)) as pool:
            started = {name: pool.submit(self._catalog, client, customer_id,
                                         name, slug)
                       for name in CATALOGS}
        cat = {}
        for name in CATALOGS:
            try:
                cat[name] = started[name].result()
            except Exception as exc:  # noqa: BLE001 - a thread's failure is this catalog's
                cat[name] = {"state": "unavailable", "items": [],
                             "error": f"{name} could not be read "
                                      f"({type(exc).__name__})."}
        # Conversion evidence: primacy joined with biddable standard goals,
        # and value verification supplied by a reviewed configuration, never
        # inferred from a default value.
        cat["conversionActions"] = self._apply_evidence(
            client, cat["conversionActions"], cat["standardGoals"])
        conversion_customer = self._conversion_customer(client, customer_id)
        ctx = {
            "clientSlug": slug, "customerId": customer_id,
            "currency": base["currency"],
            "accountCurrency": base.get("accountCurrency") or base["currency"],
            "accountToday": base.get("accountToday") or "",
            "timezone": base.get("timezone") or "",
            "apiVersion": config.GADS_API_VERSION,
            "conversionCustomerId": conversion_customer,
            "automationTypes": list(plan_mod.AUTOMATIONS.values()),
            **cat,
        }
        # Round 37: locations and languages are read here, not borrowed
        # from the Search studio. That borrow shaped them as {id, label}
        # with no resourceName, so the pickers rendered blank options and
        # the compiler would have raised on resourceName at validate; and
        # it wrapped them as {"state": "complete"} unconditionally, so a
        # failed read became an empty picker rather than a named failure.
        # The country comes first in the list; states follow, sorted.
        if ctx["locations"]["state"] == "complete":
            items = ctx["locations"]["items"]
            countries = [x for x in items if x.get("targetType") == "Country"]
            rest = sorted((x for x in items if x.get("targetType") != "Country"),
                          key=lambda x: x["name"])
            ctx["locations"] = {**ctx["locations"], "items": countries + rest}
        if ctx["languages"]["state"] == "complete":
            ctx["languages"] = {**ctx["languages"], "items": sorted(
                ctx["languages"]["items"],
                key=lambda x: (x["name"] != "English", x["name"]))}
        ctx["contextRevision"] = self.seed(ctx)
        return ctx

    def _conversion_customer(self, client, customer_id) -> str:
        """Which account owns this one's conversion tracking.

        A manager account can own conversions for the accounts under it,
        and the compiler refuses to create a custom goal across that
        boundary in one mutate. Unreadable means unreadable: it returns
        empty, and the compiler then refuses rather than assuming the
        account owns its own."""
        studio = self._studio()
        try:
            rows = studio._gads_search(client, (  # noqa: SLF001
                "SELECT customer.conversion_tracking_setting"
                ".google_ads_conversion_customer FROM customer LIMIT 1"))
        except Exception:  # noqa: BLE001 - an unreadable setting is not a match
            return ""
        setting = (((rows or [{}])[0].get("customer") or {})
                   .get("conversionTrackingSetting") or {})
        owner = str(setting.get("googleAdsConversionCustomer") or "")
        return owner.rsplit("/", 1)[-1] if owner else ""

    def _recorded_value_ids(self, client) -> set:
        """Conversion actions the account has actually been paid on.

        2026-09-14 (Jefe): "at times the troas bidding strategy wasn't
        allowed to be selected even though the purchase conversion action
        has revenue coming into it." The Search studio was fixed for this in
        round 63 and Performance Max was not, so the same account could pick
        target ROAS on one builder and be refused on the other.

        The reviewed configuration says values are correct. This says values
        are arriving, which is a different sentence and a weaker one, but an
        action Google has recorded revenue against for thirty days is not an
        action with no values. A failed read returns empty, so it can only
        ever add a signal and never be the reason a strategy is refused.
        """
        # _studio() returns the MODULE, and the Search studio carries this on
        # its host class, so studio._recorded_conversion_value raised
        # AttributeError and the blanket except turned a wiring mistake into
        # a confident empty set. Live proof of the cost: Search reported three
        # actions with recorded revenue on this account and PMax reported
        # none, on the same day, from the same data. The read is done here
        # against the same module level search the rest of this file already
        # borrows, and only the network call is allowed to fail quietly.
        studio = self._studio()
        query = ("SELECT conversion_action.id, metrics.all_conversions_value "
                 "FROM conversion_action "
                 "WHERE segments.date DURING LAST_30_DAYS")
        try:
            rows = studio._gads_search(client, query)  # noqa: SLF001
        except Exception:  # noqa: BLE001 - an unreadable account adds nothing
            return set()
        out = set()
        for row in rows or []:
            ident = (row.get("conversionAction") or {}).get("id")
            try:
                value = float((row.get("metrics") or {})
                              .get("allConversionsValue") or 0)
            except (TypeError, ValueError):
                value = 0.0
            if ident and value > 0:
                out.add(str(ident))
        return out

    def _verified_value_ids(self, client) -> set:
        """Conversion actions whose VALUES are known to be sent.

        Read from the client's own reviewed tracking configuration, which
        a person fills in after checking the tag. Nothing here infers it,
        so an account with no reviewed configuration simply cannot use
        value bidding, and the builder says why."""
        raw = (client or {}).get("verified_conversion_values") or []
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.split(",")]
        return {str(x).strip() for x in raw if str(x).strip()}

    @staticmethod
    def seed(ctx) -> str:
        """A digest of every account fact an approval rests on.

        The Search approval covers account, currency, ceiling and goals.
        A v2 campaign also depends on who owns the conversions, which
        actions exist and whether each is primary and value verified,
        which standard goals are biddable, which assets and audiences are
        available to pick, which merchant links are active, and which API
        version compiled it. A fact outside this digest is a fact that
        can change between approval and publish without anyone noticing."""
        def ids(name, *fields):
            block = ctx.get(name) or {}
            if block.get("state") != "complete":
                return f"{name}:unavailable"
            return sorted([str(item.get(f)) for f in fields]
                          for item in block.get("items") or [])
        return hashlib.sha256(_canonical({
            "customer": ctx.get("customerId"),
            "currency": ctx.get("accountCurrency"),
            "conversionCustomer": ctx.get("conversionCustomerId"),
            "apiVersion": ctx.get("apiVersion"),
            "automations": sorted(ctx.get("automationTypes") or []),
            "actions": ids("conversionActions", "id", "enabled",
                           "accountPrimary", "valueVerified"),
            "standardGoals": ids("standardGoals", "category", "origin",
                                 "biddable"),
            "assets": ids("assets", "id", "type", "width", "height"),
            "audiences": ids("audiences", "id", "scope"),
            "merchants": ids("merchants", "id", "status"),
            "userLists": ids("userLists", "id", "type"),
            "locations": ids("locations", "id"),
            "languages": ids("languages", "id"),
        })).hexdigest()

    # ----------------------------------------------------- audience wrap

    def audience_from_list(self, slug, actor, user_list_id) -> dict:
        """Create an Audience whose only dimension is one user list.

        Round 37. A customer match list is a UserList; a Performance Max
        asset group signal takes an Audience. Google's remarketing docs
        are explicit that these are different resources and that an
        Audience wraps segments, one of which may be a UserListSegment.
        So this is the bridge, and it is the ONLY thing it does: it
        creates one CUSTOMER scoped Audience pointing at one existing
        list. It does not read, copy, move or change the list, and it
        creates nothing else.

        The list is chosen from the server's own catalog, never from the
        request: a browser that could name any resource could point an
        audience at a list in an account this client does not own."""
        import requests

        from src import auth, config
        _plan, catalogs = self._modules()
        client = self._client(slug)
        ctx = self.context(slug, actor)
        customer_id = ctx["customerId"]
        block = ctx.get("userLists") or {}
        if block.get("state") != "complete":
            raise Denied(409, "The account's lists could not be read, so none "
                              "can be wrapped in an audience. "
                              + str(block.get("error") or ""))
        wanted = str(user_list_id or "")
        found = [x for x in block.get("items") or [] if str(x.get("id")) == wanted]
        if len(found) != 1:
            raise Denied(404, "That list is not in this account's open lists.")
        chosen = found[0]
        # Round 104g: read only no longer refuses. Every GA4 list in an
        # account is read only (the account cannot edit its members), and
        # those are exactly the lists people use as Performance Max
        # signals. Whether a given list can sit in an Audience is Google's
        # call, and a refusal comes back below in Google's words.
        resource = str(chosen.get("resourceName") or "")
        if not re.fullmatch(rf"customers/{customer_id}/userLists/\d+", resource):
            raise Denied(409, "That list does not belong to this account.")
        name = str(chosen.get("name") or wanted)
        operation = {"create": {
            "name": name,
            "description": (f"{_made_by(client)} from Google Ads list "
                            f"{wanted} so it can be used as a Performance Max "
                            f"asset group signal."),
            "scope": "CUSTOMER",
            "dimensions": [{"audienceSegments": {"segments": [
                {"userList": {"userList": resource}}]}}]}}
        url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
               f"/customers/{customer_id}/audiences:mutate")
        action = "pmax_audience_from_list"
        detail = {"userList": resource, "name": name}
        # Round 541: the guards before anything is sent, a write_log row for
        # every outcome.
        run_id = self._gate(slug, actor, client, action, customer_id, detail)
        want = frozenset({("userList", resource)})
        # Round 552: an earlier try whose answer was lost may have made it.
        lost = self._lost_tries(slug, action, customer_id, name)
        there, later = self._earlier_made(slug, client, customer_id, "audience", name, want,
                                          action, detail, lost, run_id)
        if there:
            return {"audience": there, "audienceId": there.rsplit("/", 1)[-1],
                    "name": name, "readBack": True, "message": ALREADY_THERE}
        headers = auth.google_ads_headers(client)
        try:
            response = requests.post(url, headers=headers, timeout=(4, 20),
                                     json={"operations": [operation],
                                           "partialFailure": False})
            response.raise_for_status()
            body = response.json()
        except Exception as exc:  # noqa: BLE001 - Google's own words
            cause = catalogs._cause(exc)  # noqa: SLF001
            status = self._failed_status(exc)
            self._audit(slug, actor, action, detail, status=status,
                        run_id=run_id, customer_id=customer_id, message=cause)
            if status == "UNKNOWN":
                made = self._read_back_lost(slug, client, customer_id, "audience", name,
                                            want, action, detail, run_id, lost)
                return {"audience": made, "audienceId": made.rsplit("/", 1)[-1],
                        "name": name, "readBack": True, "message": READ_BACK_FOUND}
            raise Denied(502, "Google refused to create the audience: "
                              + cause) from None
        results = (body or {}).get("results") or []
        made = str((results[0] or {}).get("resourceName") or "") if results else ""
        if not made:
            # Never a claimed id. A mutate whose result this cannot read is
            # an UNKNOWN; round 552 reads the account back at once.
            self._audit(slug, actor, action, detail, status="UNKNOWN", run_id=run_id,
                        customer_id=customer_id,
                        message="Google answered with no audience resource name.")
            made = self._read_back_lost(slug, client, customer_id, "audience", name,
                                        want, action, detail, run_id, lost)
            return {"audience": made, "audienceId": made.rsplit("/", 1)[-1],
                    "name": name, "readBack": True, "message": READ_BACK_FOUND}
        self._audit(slug, actor, action, dict(detail, audience=made), run_id=run_id,
                    customer_id=customer_id, resources=[made])
        self._settle_tries(slug, action, customer_id, detail, lost, *later, want)
        return {"audience": made, "audienceId": made.rsplit("/", 1)[-1],
                "name": name}

    CUSTOM_MEMBER_TYPES = ("KEYWORD", "URL")
    CUSTOM_MEMBER_MAX = 100          # our request budget, not a Google limit
    CUSTOM_MEMBER_CHARS = 200

    def custom_audience(self, slug, actor, name, members) -> dict:
        """Create one custom audience from keywords and URLs.

        Round 39, from audiences/custom-audiences read in full: new custom
        audiences can only be created with type AUTO ("You can only set
        the type of new custom audiences to AUTO"), members are keywords,
        URLs or app IDs, and members combine with OR logic, which the
        panel says so nobody builds an intersection that does not exist.
        App members are deliberately not offered: this product has no app
        campaigns to point one at, and an option with no consumer is a
        trap.

        The audience itself targets nothing until a campaign uses it, so
        this is a light write like the list wrap above, but it is audited
        the same way because it changes the account."""
        import requests

        from src import auth, config
        _plan, catalogs = self._modules()
        client = self._client(slug)
        ctx = self.context(slug, actor)
        customer_id = ctx["customerId"]
        clean_name = str(name or "").strip()
        if not 1 <= len(clean_name) <= 128:
            raise Denied(400, "Name the custom audience, up to 128 characters.")
        rows = []
        seen = set()
        for m in (members or []):
            if not isinstance(m, dict):
                raise Denied(400, "Each member is an object.")
            kind = str(m.get("type") or "").upper()
            value = str(m.get("value") or "").strip()
            if kind not in self.CUSTOM_MEMBER_TYPES:
                raise Denied(400, "Members are KEYWORD or URL. App members "
                                  "are not offered here.")
            if not 1 <= len(value) <= self.CUSTOM_MEMBER_CHARS:
                raise Denied(400, "Each member needs a value under "
                                  f"{self.CUSTOM_MEMBER_CHARS} characters.")
            if kind == "URL" and not value.lower().startswith(("http://", "https://")):
                raise Denied(400, "A URL member starts with http:// or https://.")
            key = (kind, value.lower())
            if key in seen:
                continue
            seen.add(key)
            rows.append({"memberType": kind,
                         ("keyword" if kind == "KEYWORD" else "url"): value})
        if not rows:
            raise Denied(400, "Add at least one keyword or URL member.")
        if len(rows) > self.CUSTOM_MEMBER_MAX:
            raise Denied(400, f"At most {self.CUSTOM_MEMBER_MAX} members in "
                              "one custom audience from here.")
        operation = {"create": {
            "name": clean_name,
            "description": f"{_made_by(client)}.",
            # The doc's own rule, kept literally: new custom audiences can
            # only be created with type AUTO; Google interprets the intent.
            "type": "AUTO",
            "status": "ENABLED",
            "members": rows}}
        url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
               f"/customers/{customer_id}/customAudiences:mutate")
        action = "pmax_custom_audience"
        detail = {"name": clean_name, "memberCount": len(rows)}
        # Round 541: one permission check covers the create and its wrap
        # (one request from one person); each send leaves its own row.
        run_id = self._gate(slug, actor, client, action, customer_id, detail)
        headers = auth.google_ads_headers(client)
        members_want = _readback().members_key(rows)
        # Round 552: an earlier try whose answer was lost may have made the
        # custom audience (and its wrap); read the account before sending.
        lost = self._lost_tries(slug, action, customer_id, clean_name)
        # Review B552-1: a wrap lost after its custom audience was made leaves
        # its own note; the account is read then too, or the retry would send
        # the custom create again and Google would refuse the name.
        wrap_lost = self._lost_tries(slug, "pmax_audience_from_custom", customer_id, clean_name)
        probe = None if (lost == [] and wrap_lost != []) else lost
        made, later = self._earlier_made(slug, client, customer_id, "custom", clean_name,
                                         members_want, action, detail, probe, run_id)
        if made:
            return self._wrap_custom(slug, actor, client, customer_id, headers, catalogs,
                                     clean_name, made, len(rows), run_id,
                                     {"readBack": True, "message": ALREADY_THERE})
        # Round 104 live: the first real call ever made here was refused,
        # "Unknown name partialFailure: Cannot find field". Unlike the
        # audiences and campaign mutates, MutateCustomAudiencesRequest has
        # no partial_failure field (only validate_only), so round 39's
        # create had never once succeeded. Sent without it.
        try:
            response = requests.post(url, headers=headers, timeout=(4, 20),
                                     json={"operations": [operation]})
            response.raise_for_status()
            body = response.json()
        except Exception as exc:  # noqa: BLE001 - Google's own words
            cause = catalogs._cause(exc)  # noqa: SLF001
            status = self._failed_status(exc)
            self._audit(slug, actor, action, detail, status=status,
                        run_id=run_id, customer_id=customer_id, message=cause)
            if status != "UNKNOWN":
                raise Denied(502, "Google refused to create the custom audience: "
                                  + cause) from None
            body = None
        results = (body or {}).get("results") or []
        made = str((results[0] or {}).get("resourceName") or "") if results else ""
        if not made:
            if body is not None:
                self._audit(slug, actor, action, detail, status="UNKNOWN", run_id=run_id,
                            customer_id=customer_id,
                            message="Google answered with no custom audience resource name.")
            # Round 552: read the account back at once.
            made = self._read_back_lost(slug, client, customer_id, "custom", clean_name,
                                        members_want, action, detail, run_id, lost)
            return self._wrap_custom(slug, actor, client, customer_id, headers, catalogs,
                                     clean_name, made, len(rows), run_id,
                                     {"readBack": True, "message": READ_BACK_FOUND})
        self._audit(slug, actor, action, dict(detail, customAudience=made), run_id=run_id,
                    customer_id=customer_id, resources=[made])
        self._settle_tries(slug, action, customer_id, detail, lost, *later, members_want)
        return self._wrap_custom(slug, actor, client, customer_id, headers, catalogs,
                                 clean_name, made, len(rows), run_id, {})

    def _wrap_custom(self, slug, actor, client, customer_id, headers, catalogs,
                     clean_name, made, member_count, run_id, extra) -> dict:
        """The signal wrap of a custom audience (round 104), split out in
        round 552 so a custom audience found by a read back is wrapped the
        same way, after the same check of the account."""
        import requests

        from src import config
        out = {"customAudience": made,
               "customAudienceId": made.rsplit("/", 1)[-1],
               "name": clean_name, "memberCount": member_count, **extra}
        # Round 104 (Jefe: "does the create custom audience work"). It
        # created the CustomAudience and stopped, and an asset group
        # signal takes an Audience, not a CustomAudience, so nothing built
        # here was ever selectable in the builder. The same wrap the list
        # path does: one CUSTOMER scoped Audience whose only segment is
        # this custom audience. Two writes, reported separately: if the
        # wrap fails the custom audience still exists and the reply says
        # so, with Google's words, instead of pretending neither happened.
        wrap = {"create": {
            "name": clean_name,
            "description": (f"{_made_by(client)} from custom audience "
                            f"{out['customAudienceId']} so it can be used as "
                            "a Performance Max asset group signal."),
            "scope": "CUSTOMER",
            "dimensions": [{"audienceSegments": {"segments": [
                {"customAudience": {"customAudience": made}}]}}]}}
        wrap_url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
                    f"/customers/{customer_id}/audiences:mutate")
        wrap_action = "pmax_audience_from_custom"
        wrap_detail = {"customAudience": made, "name": clean_name}
        wrap_want = frozenset({("customAudience", made)})
        wrap_lost = self._lost_tries(slug, wrap_action, customer_id, clean_name)
        try:
            there, wrap_later = self._earlier_made(slug, client, customer_id, "audience",
                                                   clean_name, wrap_want, wrap_action,
                                                   wrap_detail, wrap_lost, run_id)
        except Denied as exc:
            out["wrapError"] = ("The custom audience exists in the account, but "
                                "it could not be wrapped as an asset group "
                                "signal: " + str(exc))
            return out
        if there:
            out.update(audience=there, audienceId=there.rsplit("/", 1)[-1], readBack=True,
                       message=ALREADY_THERE)
            return out
        try:
            wrapped = requests.post(wrap_url, headers=headers, timeout=(4, 20),
                                    json={"operations": [wrap],
                                          "partialFailure": False})
            wrapped.raise_for_status()
            wrap_rn = str(((wrapped.json() or {}).get("results") or [{}])[0]
                          .get("resourceName") or "")
        except Exception as exc:  # noqa: BLE001 - Google's own words
            cause = catalogs._cause(exc)  # noqa: SLF001
            status = self._failed_status(exc)
            self._audit(slug, actor, wrap_action, wrap_detail,
                        status=status, run_id=run_id,
                        customer_id=customer_id, message=cause)
            if status == "UNKNOWN":
                return self._wrap_read_back(slug, client, customer_id, clean_name, wrap_want,
                                            wrap_action, wrap_detail, run_id, out, wrap_lost)
            out["wrapError"] = ("The custom audience exists in the account, "
                                "but it could not be wrapped as an asset "
                                "group signal: " + cause)
            return out
        if wrap_rn:
            self._settle_tries(slug, wrap_action, customer_id, wrap_detail, wrap_lost, *wrap_later,
                               wrap_want)
            out["audience"] = wrap_rn
            out["audienceId"] = wrap_rn.rsplit("/", 1)[-1]
            self._audit(slug, actor, "pmax_audience_from_custom",
                        {"customAudience": made, "audience": wrap_rn,
                         "name": clean_name}, run_id=run_id,
                        customer_id=customer_id, resources=[wrap_rn])
        else:
            self._audit(slug, actor, wrap_action, wrap_detail,
                        status="UNKNOWN", run_id=run_id, customer_id=customer_id,
                        message="Google answered with no audience resource name.")
            return self._wrap_read_back(slug, client, customer_id, clean_name, wrap_want,
                                        wrap_action, wrap_detail, run_id, out, wrap_lost)
        return out

    def _wrap_read_back(self, slug, client, customer_id, name, want, action, detail,
                        run_id, out, lost) -> dict:
        """Round 552: a wrap whose answer was lost, read back at once."""
        try:
            there = self._read_back_lost(slug, client, customer_id, "audience", name, want,
                                         action, detail, run_id, lost)
        except Denied as exc:
            out["wrapError"] = ("The custom audience exists in the account. "
                                + str(exc))
            # Round 565 (review R563-N1): the check page settles the wrap
            # on its own action (lost_answers.open_shared), so it is linked.
            if exc.link:
                out["lostUrl"] = exc.link
            return out
        out.update(audience=there, audienceId=there.rsplit("/", 1)[-1], readBack=True,
                   message=READ_BACK_FOUND)
        return out

    # ------------------------------------------------------- read backs
    # Round 552: an audience create whose answer was lost leaves a note in
    # LOST_AUDIENCES (one per client, action, account and name) with the run
    # ids still UNKNOWN. Only a create with such a note reads the account
    # first, so an ordinary create costs no extra read.

    def _lost_ref(self, slug, action, customer_id, name):
        return lost_note_ref(self._db(), slug, action, customer_id, name)

    def _lost_tries(self, slug, action, customer_id, name):
        """The run ids of earlier tries of this create still UNKNOWN: [] when
        none, None when the note cannot be read (then the account is read
        anyway)."""
        try:
            snap = self._lost_ref(slug, action, customer_id, name).get()
            if not getattr(snap, "exists", False):
                return _Lost()
            d = snap.to_dict() or {}
            if d.get("slug") != slug:
                return _Lost()
            runs = [str(r) for r in d.get("runs") or [] if r]
            if not runs and d.get("read_first") is True:
                # Review B563-1: a person saw an earlier try in the account,
                # so the account is read first, as for an unread note.
                return None
            wants = d.get("wants") if isinstance(d.get("wants"), dict) else {}
            return _Lost(runs, {r: str(wants[r]) for r in runs if isinstance(wants.get(r), str)})
        except Exception:  # noqa: BLE001 - unread: check the account
            return None

    def _remember_try(self, slug, action, customer_id, name, run_id, lost, want) -> None:
        """Best effort: the note that makes the next try read the account.
        Round 557: each run keeps the fingerprint of what it asked for.

        Round 562 (review R557-N1): one atomic write that adds this run and
        its fingerprint to whatever the note holds now (an array union and a
        merged map), never a read then a whole rewrite. So two tries noted at
        the same moment both stay, a note that could not be read is added to
        (review N552-2), and a run another request just settled is never put
        back from this request's older copy of the note (lost is not
        rewritten)."""
        try:
            from google.cloud import firestore
            self._lost_ref(slug, action, customer_id, name).set(
                {"slug": slug, "action": action, "customer_id": str(customer_id or ""),
                 "name": name, "runs": firestore.ArrayUnion([run_id]),
                 "wants": {run_id: _want_key(want)}, "updated_at": time.time()},
                merge=True)
        except Exception:  # noqa: BLE001
            pass

    def _settle_tries(self, slug, action, customer_id, detail, lost, status, resource, want) -> None:
        """Close the earlier tries' UNKNOWN rows and clear the note. APPLIED
        when the account shows what they made (live, or since removed);
        UNVERIFIED when this send made it and the account shows nothing of
        theirs under this name (round 552 review B552-3: a renamed one
        cannot be ruled out, so it is never called ABSENT). The note stays
        when a closing row could not be written.

        Round 557 (Codex C552-1): only the tries that asked for this same
        content (want) are closed. A try that asked for something else, or
        one noted before fingerprints were kept, stays UNKNOWN in the note:
        evidence for other content says nothing about it."""
        if not lost:
            return
        key, wants = _want_key(want), _wants_of(lost)
        mine = [run for run in lost if wants.get(run) == key]
        if not mine:
            return
        written = [self._close_run(slug, action, customer_id, detail, run, resource, status)
                   for run in mine]
        if not all(written):
            return
        try:
            # Round 562 (review R557-N1): an array remove of exactly the runs
            # closed here, so a try noted meanwhile by another request stays;
            # their fingerprints leave the map too (review N562-1).
            from google.cloud import firestore
            from google.cloud.firestore_v1.field_path import FieldPath
            gone = {FieldPath("wants", run).to_api_repr(): firestore.DELETE_FIELD
                    for run in mine}
            self._lost_ref(slug, action, customer_id, str(detail.get("name") or "")).update(
                {"runs": firestore.ArrayRemove(mine), "settled_at": time.time(), **gone})
        except Exception:  # noqa: BLE001
            pass

    def _audiences_named(self, client, customer_id, kind, name) -> list:
        """Round 552: the account's live audiences (or custom audiences) of
        this exact name. Raises on a failed or incomplete read."""
        return _readback().find_audiences(
            lambda query: self._search(client, customer_id, query), kind, name)

    def _earlier_made(self, slug, client, customer_id, kind, name, want, action,
                      detail, lost, run_id) -> tuple:
        """Round 552: the check before a send, only when an earlier try was
        lost (or its note cannot be read). Returns (there, later):
          there  the resource name of the one live audience of this name
                 that is this create, after closing the earlier tries' rows
                 and an OBSERVED row for this run; "" when the account has
                 none live, or cannot be read (the send goes ahead: Google
                 keeps the names unique, so it can never make a second one);
          later  how the earlier tries close if this send makes it: APPLIED
                 when a removed audience of this name is this create (made,
                 then removed), else UNVERIFIED.
        Denied(409) when the live name holds something else."""
        later = ("UNVERIFIED", "")
        if lost == []:
            return "", later
        try:
            found = _readback().find_audiences(
                lambda query: self._search(client, customer_id, query), kind, name,
                include_removed=True)
        except Exception:  # noqa: BLE001 - the send goes ahead, Google refuses a duplicate
            return "", later
        live = [f for f in found if f["status"] != "REMOVED"]
        gone = [f for f in found if f["status"] == "REMOVED" and f["content"] == want]
        if gone:
            later = ("APPLIED", gone[0]["resourceName"])
        if not live:
            return "", later
        if len(live) == 1 and live[0]["content"] == want:
            there = live[0]["resourceName"]
            self._settle_tries(slug, action, customer_id, detail, lost, "APPLIED", there, want)
            self._close_run(slug, action, customer_id, detail, run_id, there, "OBSERVED")
            return there, later
        raise Denied(409, f"An audience named \"{name}\" is already in this "
                          "Google Ads account and holds something else, so "
                          "nothing was sent. Rename that one in the account, "
                          "or choose another name here.")

    def _read_back_lost(self, slug, client, customer_id, kind, name, want, action,
                        detail, run_id, lost) -> str:
        """Round 552: right after a lost answer, read the account once. The
        one live audience of this name that is this create settles the run
        (and any earlier lost try) APPLIED by the read back; anything else
        keeps it UNKNOWN, leaves the note for the next try and says what to
        do. Never sends."""
        link = _where_to_answer(slug, run_id)
        try:
            found = self._audiences_named(client, customer_id, kind, name)
        except Exception:  # noqa: BLE001 - an unread account proves nothing
            self._remember_try(slug, action, customer_id, name, run_id, lost, want)
            raise Denied(502, LOST_UNREAD, link) from None
        if found and len(found) == 1 and found[0]["content"] == want:
            there = found[0]["resourceName"]
            self._close_run(slug, action, customer_id, detail, run_id, there)
            self._settle_tries(slug, action, customer_id, detail,
                               _Lost([r for r in (lost or []) if r != run_id], _wants_of(lost)),
                               "APPLIED", there, want)
            return there
        self._remember_try(slug, action, customer_id, name, run_id, lost, want)
        if found:
            raise Denied(502, LOST_TAKEN, link)
        raise Denied(502, LOST_NOT_YET, link)

    def _close_run(self, slug, action, customer_id, detail, run_id, resource,
                   status="APPLIED") -> bool:
        """A closing row under the run's own id, written once. Review
        B552-2: the custom audience and its wrap share a run id, so the
        closing row's id carries the action too."""
        try:
            from src.write import audit as WA
            try:
                import lost_answers as _lost
            except ImportError:  # pragma: no cover - package layout
                from portal import lost_answers as _lost
            said = {"APPLIED": "Reconciled: the earlier try did create it",
                    "OBSERVED": "Already in the account from an earlier try; nothing was sent",
                    "UNVERIFIED": ("Not found under this name, live or removed; a later "
                                   "try created it, so this one cannot be confirmed")}[status]
            WA.record(run_id=run_id, client_slug=slug, customer_id=str(customer_id or ""),
                      action=action, status=status,
                      resource_names=[resource] if resource else [],
                      payload=dict(detail, basis="read back"), message=said,
                      actor="read back", row_id=_lost.row_id(slug, f"{run_id}|{action}", status))
            return True
        except Exception:  # noqa: BLE001 - the log never fails the create
            return False

    def geo_suggest(self, slug, actor, query, country_code="") -> dict:
        """Round 41: live location suggestions for the builders' geo panel.

        Google's own SuggestGeoTargetConstants, read with the client's
        credentials. Reach rides along from Google; nothing is invented.
        A failed read is a named cause, never an empty list standing in for
        a search that did not run."""
        import requests

        from src import auth, config
        try:
            import geo_search
        except ImportError:
            from portal import geo_search
        client = self._client(slug)
        headers = auth.google_ads_headers(client)

        def post(url, json=None, timeout=None):
            return requests.post(url, headers=headers, json=json,
                                 timeout=timeout or (4, 20))
        try:
            items = geo_search.suggest(
                post, query, country_code=country_code,
                api_version=config.GADS_API_VERSION)
        except geo_search.GeoSearchError as exc:
            return {"state": "unavailable", "items": [], "error": str(exc)}
        return {"state": "complete", "items": items}

    def _audit(self, slug, actor, action, detail, *, status="APPLIED", run_id="",
               customer_id="", resources=None, message="") -> None:
        """Best effort record. A failed audit never fails the write it
        describes, and it never invents one that did not happen.

        Round 541 (circles audit Oct 24, rank 23): the record is a write_log
        row (src/write/audit.record, which never raises and keeps a row the
        warehouse refuses for replay), so these writes reach readiness, the
        change marks and the follow ups like every other write. The old
        september_writes collection, which nothing read, is retired."""
        try:
            from src.write import audit as WA
            WA.record(run_id=run_id or f"px_{uuid.uuid4().hex[:20]}", client_slug=slug,
                      customer_id=str(customer_id or ""), action=action, status=status,
                      resource_names=[str(r) for r in (resources or []) if r],
                      payload=detail or {}, message=str(message or "")[:500], actor=actor)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _failed_status(exc) -> str:
        """ERROR when Google answered and refused, UNKNOWN when
        the answer was lost or unclear (a timeout, a broken connection, a
        rate limit or a server error: the create may have landed, and the
        next account read settles it)."""
        # Review R541-N1: the round 223 rule. Google answered and refused
        # only on a 4xx other than 408 and 429; a timeout, a rate limit or a
        # server error may hide a create that landed.
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
            return "ERROR"
        return "UNKNOWN"

    def _gate(self, slug, actor, client, action, customer_id, detail) -> str:
        """Round 541: the run id when this audience create may be sent, else
        Denied(403) with the plain sentence, after a REFUSED write_log row in
        the guard's own words. The same permission the campaign builders
        pass (src/write/guards: the master switch, the client's write switch,
        the account fence, the sample refusal) and it runs before anything is
        sent. No operations are judged: an audience serves nothing."""
        from src.write import guards as G
        run_id = f"px_{uuid.uuid4().hex[:20]}"
        said, why = G.gate(client, action, customer_id, slug=slug, note="Performance Max audience")
        if said:
            self._audit(slug, actor, action, detail, status="REFUSED", run_id=run_id,
                        customer_id=customer_id, message=why)
            raise Denied(403, said)
        return run_id

    # --------------------------------------------------------- validation

    def validate(self, slug, actor, plan, ask_google=True) -> dict:
        """Compile against fresh facts, then ask Google what it thinks.

        Two verdicts, never merged. The compiler passing means this
        system's rules are satisfied. Google validating means Google's
        are. A builder that showed one number for both would let a
        campaign Google has never seen look approved."""
        plan_mod, _catalogs = self._modules()
        ctx = self.context(slug, actor)
        try:
            compiled = plan_mod.compile_plan(plan, ctx)
        except plan_mod.PlanError as exc:
            return {"ok": False, "errors": [str(exc)], "fingerprint": None,
                    "operationCount": 0, "contextRevision": ctx["contextRevision"],
                    "google": {"status": "SKIPPED",
                               "message": "Google was not asked, because the "
                                          "campaign did not compile here "
                                          "first."}}
        google = {"status": "SKIPPED",
                  "message": "Google was not asked to validate this campaign."}
        if ask_google:
            google = self._ask_google(slug, actor, compiled)
        return {"ok": google["status"] != "ERROR", "errors": [],
                "fingerprint": compiled["fingerprint"],
                "operationCount": len(compiled["mutateOperations"]),
                "contextRevision": ctx["contextRevision"], "google": google,
                "operations": compiled["mutateOperations"],
                "lifecycle": compiled.get("lifecycle")}

    def _ask_google(self, slug, actor, compiled) -> dict:
        """validateOnly. Google compiles the mutate and reports what it
        would reject, creating nothing."""
        from src.write import pmax_v2
        from src.write.guards import WriteRefused
        client = self._client(slug)
        try:
            pmax_v2.execute(client, operations=compiled["mutateOperations"],
                            fingerprint=compiled["fingerprint"], actor=actor,
                            validate_only=True, dry_run=False,
                            note=str(compiled["fingerprint"].get("customerId")))
        except WriteRefused as exc:
            return {"status": "ERROR", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - Google's own words belong here
            message = self._google_message(exc)
            plan_mod, _ = self._modules()
            # Google's message plus the documented fix for every named
            # error in it. The message is never rewritten; the fix rides
            # alongside so the operator gets an action, not an enum.
            return {"status": "ERROR", "message": message,
                    "fixes": plan_mod.explain_google_error(message)}
        message = "Google compiled this exact campaign and created nothing."
        lifecycle = compiled.get("lifecycle")
        if lifecycle:
            # Round 104: the acquisition goal is a second service, so it
            # gets its own validateOnly. The campaign binding cannot be
            # validated before the campaign exists; that is said here
            # rather than implied by a green check.
            try:
                out = self._lifecycle(client, campaign_rn="", lifecycle=lifecycle,
                                      validate_only=True)
                message += " " + out["message"] + (
                    " The campaign binding itself happens after creation.")
            except Exception as exc:  # noqa: BLE001 - Google's own words belong here
                return {"status": "ERROR", "message": str(exc)}
        return {"status": "VALIDATED", "message": message}

    def _lifecycle(self, client, *, campaign_rn, lifecycle, validate_only):
        """The customer acquisition step, with the client's credentials."""
        import requests

        from src import auth, config
        try:
            import pmax_lifecycle as _lc
        except ImportError:
            from portal import pmax_lifecycle as _lc
        headers = auth.google_ads_headers(client)
        customer_id = str(client.get("gads_customer_id") or "").replace("-", "")

        def post(url, json=None, timeout=None):
            return requests.post(url, headers=headers, json=json,
                                 timeout=timeout or (4, 20))

        def search(query):
            return self._studio()._gads_search(client, query)  # noqa: SLF001
        try:
            return _lc.apply(post=post, search=search, customer_id=customer_id,
                             campaign_rn=campaign_rn, mode=lifecycle["mode"],
                             value=int(lifecycle["valueMicros"]) / 1_000_000,
                             api_version=config.GADS_API_VERSION,
                             validate_only=validate_only)
        except _lc.LifecycleError as exc:
            raise Denied(502, str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - review 104e: a transport
            # failure here must still be a Denied, because publish runs this
            # AFTER the campaign exists and records the outcome either way;
            # a raw exception would leave the approval stuck in SENDING with
            # a real campaign in the account.
            raise Denied(502, "The customer acquisition step did not reach "
                              f"Google: {type(exc).__name__}: {exc}") from None

    @staticmethod
    def _google_message(exc) -> str:
        """Google's innermost complaint, not the envelope around it."""
        raw = str(exc)
        try:
            # The body may carry a prefix from whoever raised it; the JSON
            # starts at the first brace.
            body = json.loads(raw[raw.index("{"):]) if "{" in raw else {}
            errors = (((body.get("error") or {}).get("details") or [{}])[0]
                      .get("errors") or [])
            if errors:
                # Round 104: every error, each with the value Google named
                # as its trigger. One search theme out of fifty violating a
                # policy is only actionable if the reply says which one.
                lines = []
                for err in errors[:12]:
                    where = ".".join(
                        str(e.get("fieldName") or "")
                        for e in ((err.get("location") or {})
                                  .get("fieldPathElements") or []) if e.get("fieldName"))
                    trigger = str((err.get("trigger") or {}).get("stringValue") or "")
                    lines.append(f"{err.get('message') or 'Google refused the campaign.'}"
                                 + (f" [{trigger}]" if trigger else "")
                                 + (f" ({where})" if where else ""))
                if len(errors) > 12:
                    lines.append(f"and {len(errors) - 12} more")
                return " · ".join(lines)
            message = (body.get("error") or {}).get("message")
            if message:
                return str(message)
        except Exception:  # noqa: BLE001 - an unparsable body is still a cause
            pass
        return raw[:600] or "Google refused the campaign without a message."

    # ----------------------------------------------------------- approval

    def approve(self, slug, actor, plan) -> dict:
        """Bind this person to this exact campaign, for thirty minutes.

        Google has to have validated it. A local compile is not an
        approval, because the thing being approved is a campaign Google
        will accept, and only Google can say that."""
        result = self.validate(slug, actor, plan, ask_google=True)
        if not result["ok"] or result["google"]["status"] != "VALIDATED":
            raise Denied(422, result["google"]["message"]
                         if result["errors"] == [] else result["errors"][0])
        ctx_revision = result["contextRevision"]
        token = secrets.token_urlsafe(24)
        now = time.time()
        self._db().collection(APPROVALS).document(
            hashlib.sha256(token.encode()).hexdigest()).set({
                "slug": slug, "actor": actor,
                "customer_id": result["fingerprint"]["customerId"],
                "context_revision": ctx_revision,
                "fingerprint": result["fingerprint"],
                "plan_json": json.dumps(plan, separators=(",", ":")),
                "operation_count": result["operationCount"],
                "budget_micros": int(result["fingerprint"]["budgetMicros"]),
                "status": "READY", "created_at": now,
                "idempotency_key": secrets.token_urlsafe(16),
                "expires_at": now + APPROVAL_TTL_SECONDS})
        fp = result["fingerprint"]
        inherit = ("" if fp.get("conversionActionsPinned") else
                   " This campaign will follow whatever the account's primary "
                   "conversion goals are when it serves, which can change "
                   "after this approval.")
        return {"token": token,
                "expiresAt": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + APPROVAL_TTL_SECONDS)),
                "summary": {
                    "operationCount": result["operationCount"],
                    "assetGroups": fp.get("assetGroupCount"),
                    "goalMode": fp.get("goalMode"),
                    "conversionActionsPinned": fp.get("conversionActionsPinned"),
                    "standardGoalsDisabled": fp.get("standardGoalsDisabled"),
                    "message": (
                        f"Google validated this exact campaign "
                        f"({result['operationCount']} operations, nothing "
                        f"created). Publishing creates it PAUSED." + inherit)}}

    # ------------------------------------------------------------ publish

    def publish(self, slug, actor, token) -> dict:
        """Recompile from fresh facts and refuse if anything moved.

        Two comparisons. The context seed catches the ACCOUNT changing:
        a goal that stopped being primary, an asset that was deleted, a
        merchant link that was revoked. The operation hash catches the
        CAMPAIGN changing. Either one means the thing about to be created
        is not the thing that was reviewed."""
        doc_id = hashlib.sha256(str(token or "").encode()).hexdigest()
        ref = self._db().collection(APPROVALS).document(doc_id)
        snap = ref.get()
        held = snap.to_dict() if snap.exists else None
        if not held:
            raise Denied(404, "That approval is not on record. Validate and "
                              "approve the campaign again.")
        if held.get("slug") != slug or held.get("actor") != actor:
            raise Denied(403, "That approval belongs to another person or "
                              "another client.")
        if _readback().is_lost(held):
            # Round 550: the earlier send lost its answer (or its claim went
            # stale). Read the account back; nothing is ever sent again here.
            return self._reconcile_held(slug, ref, snap, doc_id, held)
        if held.get("status") == "ABSENT":
            raise Denied(409, "The earlier attempt created nothing. Validate "
                              "and approve the campaign again before "
                              "publishing.")
        if held.get("status") != "READY":
            raise Denied(409, f"That approval was already used "
                              f"({held.get('status')}).")
        if time.time() > float(held.get("expires_at") or 0):
            # Do not overwrite a concurrently claimed approval.
            try:
                ref.update({"status": "EXPIRED"}, option=self._db().write_option(last_update_time=snap.update_time))
            except Exception:
                pass
            raise Denied(409, "That approval expired. Review the campaign and "
                              "approve it again.")
        plan = json.loads(held["plan_json"])
        fresh = self.validate(slug, actor, plan, ask_google=False)
        if fresh["errors"]:
            raise Denied(409, "The campaign no longer compiles against the "
                              "account as it is now: " + fresh["errors"][0])
        if fresh["contextRevision"] != held["context_revision"]:
            raise Denied(409, "The account changed after this campaign was "
                              "approved. Review it again; nothing was "
                              "created.")
        if (fresh["fingerprint"]["operationsSha256"]
                != held["fingerprint"]["operationsSha256"]):
            raise Denied(409, "The campaign changed after it was approved. "
                              "Review it again; nothing was created.")
        held_fp = held.get("fingerprint") or {}
        if (fresh["fingerprint"].get("lifecycleMode", "STANDARD")
                != held_fp.get("lifecycleMode", "STANDARD")
                or fresh["fingerprint"].get("newCustomerValueMicros")
                != held_fp.get("newCustomerValueMicros")):
            raise Denied(409, "The customer acquisition setting changed after "
                              "approval. Review it again; nothing was created.")
        # Claimed before sending, so a retry cannot create a second campaign.
        # READY -> SENDING must be atomic: two requests can both read READY
        # before fresh validation finishes. Only the unchanged snapshot wins.
        # Round 550: the claim also records what a read back needs. The
        # create has its own run id: pm_<id> is the lifecycle rows' run
        # (R541-N4), and lost_answers.open_runs settles a run on any of its
        # rows, so a shared id would let the create hide a lost goal bind.
        run_id = f"pm_{doc_id[:20]}_create"
        try:
            ref.update({"status": "SENDING", "claimed_at": time.time(),
                        "run_id": run_id, "action": "create_pmax_v2",
                        "campaign_name": str(plan.get("name") or ""),
                        "campaign_type": "PERFORMANCE_MAX"},
                       option=self._db().write_option(last_update_time=snap.update_time))
        except Exception as exc:
            raise Denied(409, "This approval changed or could not be claimed. Reload before retrying.") from exc
        from src.write import pmax_v2
        from src.write.guards import WriteRefused
        client = self._client(slug)
        try:
            out = pmax_v2.execute(
                client, operations=fresh["operations"],
                fingerprint=fresh["fingerprint"], run_id=run_id, actor=actor,
                validate_only=False, dry_run=False,
                note=str(plan.get("name") or ""))
        except WriteRefused as exc:
            ref.set({**held, "status": "REFUSED", "error": str(exc)})
            raise Denied(422, str(exc))
        except pmax_v2.PmaxUnknown as exc:
            self._hold_unknown(ref, held, plan, fresh, exc,
                               getattr(exc, "run_id", "") or run_id)
            raise Denied(502, "Google did not confirm the campaign, so "
                              "whether it was created is unknown. Check the "
                              "account before trying again: " + str(exc))
        except pmax_v2.PmaxV2Error as exc:
            # Round 550: Google answered and refused (or the send never
            # left), so nothing was created.
            message = self._google_message(exc)
            ref.set({**held, "status": "ERROR", "error": message,
                     "run_id": run_id})
            raise Denied(502, "Google refused the campaign, so nothing was "
                              "created: " + message)
        except Exception as exc:  # noqa: BLE001
            # UNKNOWN, not failed. The mutate may have landed; the next
            # reader reconciles against the account rather than guessing.
            self._hold_unknown(ref, held, plan, fresh, exc, run_id)
            raise Denied(502, "Google did not confirm the campaign, so "
                              "whether it was created is unknown. Check the "
                              "account before trying again: "
                              + self._google_message(exc))
        names = out.get("resource_names") or []
        record = {**held, "status": "APPLIED", "applied_at": time.time(),
                  "resource_names": names,
                  "run_id": run_id}   # round 774 (portal31-5): the launch joins its write log run
        reply = {"status": out["status"], "resourceNames": names,
                 "changeLogLine": out.get("change_log_line") or ""}
        lifecycle = fresh.get("lifecycle")
        if lifecycle:
            # Round 104: the campaign exists PAUSED. Bind it to the
            # acquisition goal now. If Google refuses, the campaign stays
            # paused and the reply carries Google's words, so nobody
            # enables a campaign believing it excludes existing customers.
            campaign_rn = next((n for n in names
                                if re.fullmatch(r"customers/\d+/campaigns/\d+", str(n))), "")
            try:
                applied = self._lifecycle(client, campaign_rn=campaign_rn,
                                          lifecycle=lifecycle, validate_only=False)
                record["lifecycle"] = applied
                reply["lifecycle"] = {"status": "APPLIED", **applied}
                self._audit(slug, actor, "pmax_lifecycle_apply",
                            {"campaign": campaign_rn, **applied},
                            run_id=f"pm_{doc_id[:20]}",   # review R541-N4: the launch's own id
                            customer_id=str(held.get("customer_id") or ""),
                            resources=[campaign_rn])
            except Denied as exc:
                lost = str(exc).startswith("The customer acquisition step did not reach Google")
                self._audit(slug, actor, "pmax_lifecycle_apply", {"campaign": campaign_rn},
                            status="UNKNOWN" if lost else "ERROR", run_id=f"pm_{doc_id[:20]}",
                            customer_id=str(held.get("customer_id") or ""), message=str(exc))
                record["lifecycle"] = {"status": "FAILED", "error": str(exc)}
                reply["lifecycle"] = {"status": "FAILED", "message": str(exc)}
                reply["changeLogLine"] = (reply["changeLogLine"]
                                          + " Customer acquisition goal NOT applied: "
                                          + str(exc)).strip()
        ref.set(record)
        # Round 132 (L30): the success hook, after the record is APPLIED. The
        # campaign was created paused, so its follow up waits for activation
        # and nothing is read back or measured until it delivers
        # (loop_launch). It never raises into the reply.
        try:
            try:
                import loop_launch as _launch
            except ImportError:
                from portal import loop_launch as _launch
            _launch.on_publish(self._db(), slug, actor, record, approval_id=doc_id, client=client)
        except Exception:  # noqa: BLE001 - the Brain's pass opens it from the approval instead
            pass
        return reply

    # ---------------------------------------------------------- read back

    def _hold_unknown(self, ref, held, plan, fresh, exc, run_id):
        """Round 550: what the read back needs to judge a lost create."""
        fp = fresh.get("fingerprint") or held.get("fingerprint") or {}
        ref.set({**held, "status": "UNKNOWN",
                 "error": self._google_message(exc),
                 "campaign_name": str(plan.get("name") or ""),
                 "customer_id": str(fp.get("customerId") or held.get("customer_id") or ""),
                 "campaign_type": "PERFORMANCE_MAX",
                 "run_id": run_id, "action": "create_pmax_v2",
                 "unknown_at": time.time()})

    def reconcile(self, slug, actor, token_or_doc_id) -> dict:
        """Round 550: settle a Performance Max create whose answer was lost,
        by reading the account back. Addressed like publish (the approval
        token), or by the approval's document id. Never sends a create."""
        key = str(token_or_doc_id or "")
        is_id = len(key) == 64 and all(c in "0123456789abcdef" for c in key)
        doc_id = key if is_id else hashlib.sha256(key.encode()).hexdigest()
        ref = self._db().collection(APPROVALS).document(doc_id)
        snap = ref.get()
        held = snap.to_dict() if snap.exists else None
        if not held:
            raise Denied(404, "That approval is not on record.")
        if held.get("slug") != slug or held.get("actor") != actor:
            raise Denied(403, "That approval belongs to another person or "
                              "another client.")
        if not _readback().is_lost(held):
            return {"status": held.get("status"),
                    "resourceNames": held.get("resource_names") or [],
                    "message": "This approval has no unknown outcome to check."}
        return self._reconcile_held(slug, ref, snap, doc_id, held)

    def _reconcile_held(self, slug, ref, snap, doc_id, held) -> dict:
        """Round 550: the shared read back (create_readback), with the
        Performance Max launch hook. A customer acquisition goal is never
        bound by a read back: that is a second write, so the record and
        the reply say it was not applied."""
        client = self._client(slug)
        extra, note = {}, ""
        if (held.get("fingerprint") or {}).get("lifecycleMode", "STANDARD") != "STANDARD":
            why = ("The read back found the campaign but did not bind the "
                   "customer acquisition goal. Keep the campaign paused and "
                   "set the goal in the account before enabling it.")
            extra = {"lifecycle": {"status": "FAILED", "error": why}}
            note = " " + why

        def launch(record):
            try:
                try:
                    import loop_launch as _launch
                except ImportError:  # pragma: no cover - package layout
                    from portal import loop_launch as _launch
                # The success path's hook (on_publish) is on_launch with the
                # pmax source; called directly so publish keeps the one hook.
                _launch.on_launch(self._db(), slug, str(record.get("actor") or ""), record,
                                  approval_id=doc_id, source="pmax", client=client)
            except Exception:  # noqa: BLE001 - the Brain's pass opens it from the approval instead
                pass
        reply = _readback().settle_lost_create(
            db=self._db(), ref=ref, snap=snap, held=held, slug=slug,
            approval_id=doc_id,
            client=client, denied=Denied,
            search=lambda account, query: self._search(client, account, query),
            open_launch=launch, default_type="PERFORMANCE_MAX",
            default_action="create_pmax_v2", applied_note=note,
            applied_extra=extra)
        if extra and reply.get("status") == "APPLIED":
            # The goal bind did not run: recorded as the success path records
            # a bind Google refused, under the lifecycle rows' own run id.
            campaign_rn = next((n for n in reply.get("resourceNames") or []
                                if re.fullmatch(r"customers/\d+/campaigns/\d+", str(n))), "")
            self._audit(slug, str(held.get("actor") or ""), "pmax_lifecycle_apply",
                        {"campaign": campaign_rn}, status="ERROR", run_id=f"pm_{doc_id[:20]}",
                        customer_id=str(held.get("customer_id") or ""),
                        message=extra["lifecycle"]["error"])
            reply["lifecycle"] = {"status": "FAILED", "message": extra["lifecycle"]["error"]}
        return reply

    def _search(self, client, customer_id, query) -> list:
        return _readback().gads_search(client, customer_id, query)

    # ------------------------------------------------------------- drafts

    # Round 104: named draft slots. One person had exactly one draft per
    # client, so a second campaign (Jefe: "another pmax campaign only
    # doing new customer only") could only exist by overwriting the first.
    # A slot is a short name in the URL (?draft=nco); the unnamed slot is
    # the one every existing draft already lives in.
    @staticmethod
    def draft_slot(raw) -> str:
        return re.sub(r"[^a-z0-9_-]", "", str(raw or "").lower())[:32]

    def _draft_doc(self, slug, actor, slot=""):
        slot = self.draft_slot(slot)
        return self._db().collection(DRAFTS).document(
            f"{slug}:{actor}" + (f":{slot}" if slot else ""))

    def save_draft(self, slug, actor, plan, slot="") -> dict:
        doc = self._draft_doc(slug, actor, slot)
        snap = doc.get()
        revision = int(((snap.to_dict() or {}).get("revision") or 0)) + 1 \
            if snap.exists else 1
        doc.set({"slug": slug, "actor": actor, "revision": revision,
                 "slot": self.draft_slot(slot),
                 "plan_json": json.dumps(plan, separators=(",", ":")),
                 "saved_at": time.time()})
        return {"saved": True, "revision": revision,
                "slot": self.draft_slot(slot)}

    def read_draft(self, slug, actor, slot=""):
        snap = self._draft_doc(slug, actor, slot).get()
        if not snap.exists:
            return None
        try:
            return json.loads((snap.to_dict() or {}).get("plan_json") or "null")
        except ValueError:
            return None

    def list_drafts(self, slug, actor) -> list:
        """Every slot this person has saved for this client, with the
        campaign name inside it, so the builder can offer the others."""
        out = []
        try:
            docs = (self._db().collection(DRAFTS).where("slug", "==", slug)
                    .where("actor", "==", actor).stream())
            for d in docs:
                row = d.to_dict() or {}
                try:
                    name = (json.loads(row.get("plan_json") or "{}") or {}).get("name") or ""
                except ValueError:
                    name = ""
                out.append({"slot": str(row.get("slot") or ""), "name": str(name),
                            "savedAt": row.get("saved_at")})
        except Exception:  # noqa: BLE001 - the list is an aid, never a gate
            return []
        return sorted(out, key=lambda x: x["slot"])


def _readback():
    """Round 550: the shared lost create read back."""
    try:
        import create_readback as _module
    except ImportError:  # pragma: no cover - package layout
        from portal import create_readback as _module
    return _module
