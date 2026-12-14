"""The server side of the Demand Gen, Shopping and Display builders.

Round 39. One host for the three standard types, composed over PmaxHost
rather than copied from it: the account context (assets, merchants,
locations, languages, user lists, conversion actions) is the same set of
catalogs the Performance Max builder reads, read the same way, with the
same unavailable-with-cause honesty. What differs is the compiler
(standard_plans) and the validate sender (src.write.standard), because
the PMax executor's own checks are PMax shaped and must not be loosened
to fit.

Round 48 (Jefe): publishing. The three types now approve and publish on
the same terms as Search and Performance Max, and by the same gate: a
Google validateOnly run at approve time, an immutable approval token bound
to the exact operations and the account seed, a recompile-and-compare at
publish time, and the real send only when the service write switch and the
client's own write_enabled opt-in both say yes. Nothing here loosens the
PMax executor; standard uses its own validate sender (src.write.standard)
whose checks are standard shaped.
"""
import hashlib
import json
import secrets
import time

try:
    import pmax_host as _pmax_host
    import standard_plans
except ImportError:  # pragma: no cover - package path
    from portal import pmax_host as _pmax_host
    from portal import standard_plans

Denied = _pmax_host.Denied

DRAFTS = "standard_campaign_drafts"
APPROVALS = "standard_campaign_approvals"
APPROVAL_TTL_SECONDS = 30 * 60
# Round 549: the ten minute read back windows (an empty read counts as
# absence, a SENDING claim counts as lost). Round 550: they live in
# create_readback, shared with the Performance Max publish.

# URL segment -> channel type. The URL speaks lowercase; the API does not.
URL_TYPES = {"demand-gen": "DEMAND_GEN", "shopping": "SHOPPING",
             "display": "DISPLAY"}


def channel_type(segment):
    """The channel type a URL segment names, or a refusal that states the
    one truth worth stating here: Video is not buildable through the API."""
    ctype = URL_TYPES.get(str(segment or "").lower())
    if not ctype:
        raise Denied(404, "This builder compiles Demand Gen, Shopping and "
                          "Display campaigns. Video campaigns cannot be "
                          "created through the Google Ads API; video ads "
                          "are built in Demand Gen.")
    return ctype


class StandardHost:
    def __init__(self, host):
        self.host = host
        self._pmax = _pmax_host.PmaxHost(host)

    def _db(self):
        from src import store
        return store.db()

    # ------------------------------------------------------------ reading

    def context(self, slug, actor) -> dict:
        """The same catalogs the PMax builder mounts with. A Shopping
        build reads merchants from it, a Demand Gen build reads assets,
        and every read that failed says so instead of standing empty."""
        return self._pmax.context(slug, actor)

    # ------------------------------------------------------------- drafts

    def _draft_doc(self, slug, actor, ctype):
        return self._db().collection(DRAFTS).document(f"{slug}:{actor}:{ctype}")

    def save_draft(self, slug, actor, ctype, plan) -> dict:
        doc = self._draft_doc(slug, actor, ctype)
        snap = doc.get()
        revision = int(((snap.to_dict() or {}).get("revision") or 0)) + 1 \
            if snap.exists else 1
        doc.set({"slug": slug, "actor": actor, "type": ctype,
                 "revision": revision,
                 "plan_json": json.dumps(plan, separators=(",", ":")),
                 "saved_at": time.time()})
        return {"saved": True, "revision": revision}

    def read_draft(self, slug, actor, ctype):
        snap = self._draft_doc(slug, actor, ctype).get()
        if not snap.exists:
            return None
        try:
            return json.loads((snap.to_dict() or {}).get("plan_json") or "null")
        except ValueError:
            return None

    # --------------------------------------------------------- validation

    def validate(self, slug, actor, ctype, plan, ask_google=True) -> dict:
        """Two verdicts, never merged, exactly as the PMax builder keeps
        them: the compiler passing means this system's rules held, and
        only Google validating means Google's did."""
        plan = dict(plan or {})
        plan.setdefault("type", ctype)
        if plan.get("type") != ctype:
            raise Denied(400, "The draft's campaign type does not match "
                              "this builder.")
        ctx = self._pmax.context(slug, actor)
        try:
            compiled = standard_plans.compile_plan(plan, ctx)
        except standard_plans.PlanError as exc:
            return {"ok": False, "errors": [str(exc)], "fingerprint": None,
                    "operationCount": 0,
                    "contextRevision": ctx["contextRevision"],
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
                "operations": compiled["mutateOperations"],
                "contextRevision": ctx["contextRevision"], "google": google}

    # ----------------------------------------------------------- approval

    def approve(self, slug, actor, ctype, plan) -> dict:
        """Bind this person to this exact campaign for thirty minutes.

        Google has to have validated it: a local compile is not an approval,
        because the thing approved is a campaign Google will accept, and only
        Google can say that. Same contract as the PMax builder."""
        result = self.validate(slug, actor, ctype, plan, ask_google=True)
        if not result["ok"] or result["google"]["status"] != "VALIDATED":
            raise Denied(422, result["google"]["message"]
                         if result["errors"] == [] else result["errors"][0])
        fp = result["fingerprint"]
        token = secrets.token_urlsafe(24)
        now = time.time()
        self._db().collection(APPROVALS).document(
            hashlib.sha256(token.encode()).hexdigest()).set({
                "slug": slug, "actor": actor, "type": ctype,
                "customer_id": fp["customerId"],
                "context_revision": result["contextRevision"],
                "fingerprint": fp,
                "plan_json": json.dumps(plan, separators=(",", ":")),
                "operation_count": result["operationCount"],
                "budget_micros": int(fp["budgetMicros"]),
                "status": "READY", "created_at": now,
                "idempotency_key": secrets.token_urlsafe(16),
                "expires_at": now + APPROVAL_TTL_SECONDS})
        inherit = ("" if fp.get("conversionActionsPinned") else
                   " This campaign will follow whatever the account's primary "
                   "conversion goals are when it serves, which can change "
                   "after this approval.")
        return {"token": token,
                "expiresAt": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + APPROVAL_TTL_SECONDS)),
                "summary": {
                    "operationCount": result["operationCount"],
                    "goalMode": fp.get("goalMode"),
                    "budgetType": fp.get("budgetType"),
                    "conversionActionsPinned": fp.get("conversionActionsPinned"),
                    "standardGoalsDisabled": fp.get("standardGoalsDisabled"),
                    "message": (
                        f"Google validated this exact campaign "
                        f"({result['operationCount']} operations, nothing "
                        f"created). Publishing creates it PAUSED." + inherit)}}

    # ------------------------------------------------------------ publish

    def publish(self, slug, actor, ctype, token) -> dict:
        """Recompile from fresh facts and refuse if anything moved.

        Two comparisons, same as PMax: the context seed catches the account
        changing, the operation hash catches the campaign changing. Either
        means what is about to be created is not what was reviewed."""
        from src.write import standard as standard_write
        from src.write.guards import WriteRefused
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
        if held.get("type") != ctype:
            raise Denied(400, "That approval is for a different campaign type.")
        if _lost(held):
            # Round 549: the earlier send lost its answer. Read the account
            # back instead of refusing; nothing is ever sent again here.
            return self._reconcile_held(slug, ref, snap, doc_id, held)
        if held.get("status") == "ABSENT":
            raise Denied(409, "The earlier attempt created nothing. Validate "
                              "and approve the campaign again before "
                              "publishing.")
        if held.get("status") != "READY":
            raise Denied(409, f"That approval was already used "
                              f"({held.get('status')}).")
        if time.time() > float(held.get("expires_at") or 0):
            ref.set({**held, "status": "EXPIRED"})
            raise Denied(409, "That approval expired. Review the campaign and "
                              "approve it again.")
        plan = json.loads(held["plan_json"])
        fresh = self.validate(slug, actor, ctype, plan, ask_google=False)
        if fresh["errors"]:
            raise Denied(409, "The campaign no longer compiles against the "
                              "account as it is now: " + fresh["errors"][0])
        if fresh["contextRevision"] != held["context_revision"]:
            raise Denied(409, "The account changed after this campaign was "
                              "approved. Review it again; nothing was created.")
        if (fresh["fingerprint"]["operationsSha256"]
                != held["fingerprint"]["operationsSha256"]):
            raise Denied(409, "The campaign changed after it was approved. "
                              "Review it again; nothing was created.")
        run_id = "standard_" + secrets.token_hex(8)
        kind = str(fresh["fingerprint"].get("type") or "STANDARD").lower()
        try:
            # Round 549: the claim holds only on the snapshot read above, so
            # two publishes of one approval cannot both send.
            ref.update({"status": "SENDING", "claimed_at": time.time(),
                        "run_id": run_id, "action": f"create_{kind}",
                        "campaign_name": str(plan.get("name") or ""),
                        "campaign_type": _channel_type(fresh["operations"], ctype)},
                       option=self._db().write_option(last_update_time=snap.update_time))
        except Exception as exc:  # noqa: BLE001 - another request claimed it
            raise Denied(409, "Another publish of this approval started at the "
                              "same moment, so this one sent nothing. Check "
                              "the activity log.") from exc
        client = self._pmax._client(slug)  # noqa: SLF001 - one client reader
        try:
            out = standard_write.execute(
                client, operations=fresh["operations"],
                fingerprint=fresh["fingerprint"], run_id=run_id, actor=actor,
                validate_only=False, dry_run=False,
                note=str(plan.get("name") or ""))
        except WriteRefused as exc:
            ref.set({**held, "status": "REFUSED", "error": str(exc)})
            raise Denied(422, str(exc))
        except standard_write.StandardUnknown as exc:
            self._hold_unknown(ref, held, plan, fresh, ctype, exc,
                               getattr(exc, "run_id", "") or run_id,
                               getattr(exc, "action", ""))
            raise Denied(502, "Google did not confirm the campaign, so whether "
                              "it was created is unknown. Check the account "
                              "before trying again: " + str(exc))
        except standard_write.StandardError as exc:
            # Round 549: Google answered and refused (or the send never
            # left), so nothing was created.
            message = _pmax_host.PmaxHost._google_message(exc)
            ref.set({**held, "status": "ERROR", "error": message,
                     "run_id": run_id})
            raise Denied(502, "Google refused the campaign, so nothing was "
                              "created: " + message)
        except Exception as exc:  # noqa: BLE001
            self._hold_unknown(ref, held, plan, fresh, ctype, exc, run_id, "")
            message = _pmax_host.PmaxHost._google_message(exc)
            raise Denied(502, "Google did not confirm the campaign, so whether "
                              "it was created is unknown. Check the account "
                              "before trying again: " + message)
        record = {**held, "status": "APPLIED", "applied_at": time.time(),
                  "resource_names": out.get("resource_names") or [],
                  "run_id": run_id}   # round 774 (portal31-5): the launch joins its write log run
        ref.set(record)
        # Round 543 (audit rank 24): the created campaign opens its launch
        # follow up (loop_launch.on_launch), paused and awaiting activation,
        # as a Performance Max publish does. It never raises into the reply;
        # the Brain's pass opens it from the approval if this is lost.
        _open_launch(self._db, slug, actor, record, doc_id, "standard", client)
        return {"status": out["status"],
                "resourceNames": out.get("resource_names") or [],
                "changeLogLine": out.get("change_log_line") or ""}

    def _ask_google(self, slug, actor, compiled) -> dict:
        from src.write import standard as standard_write
        from src.write.guards import WriteRefused
        try:
            import pmax_plan
        except ImportError:
            from portal import pmax_plan
        client = self._pmax._client(slug)  # noqa: SLF001 - one client reader
        try:
            standard_write.execute(
                client, operations=compiled["mutateOperations"],
                fingerprint=compiled["fingerprint"], actor=actor,
                validate_only=True, dry_run=False,
                note=str(compiled["fingerprint"].get("customerId")))
        except WriteRefused as exc:
            return {"status": "ERROR", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - Google's own words belong here
            message = _pmax_host.PmaxHost._google_message(exc)
            return {"status": "ERROR", "message": message,
                    "fixes": pmax_plan.explain_google_error(message)}
        return {"status": "VALIDATED",
                "message": "Google compiled this exact campaign and created "
                           "nothing."}

    # ---------------------------------------------------------- read back

    def _hold_unknown(self, ref, held, plan, fresh, ctype, exc, run_id, action):
        """Round 549: what the read back needs to judge a lost create."""
        fp = fresh.get("fingerprint") or held.get("fingerprint") or {}
        kind = str(fp.get("type") or "STANDARD").lower()
        ref.set({**held, "status": "UNKNOWN",
                 "error": _pmax_host.PmaxHost._google_message(exc),
                 "campaign_name": str(plan.get("name") or ""),
                 "customer_id": str(fp.get("customerId") or held.get("customer_id") or ""),
                 "campaign_type": _channel_type(fresh.get("operations"), ctype),
                 "run_id": run_id, "action": action or f"create_{kind}",
                 "unknown_at": time.time()})

    def reconcile(self, slug, actor, token_or_doc_id) -> dict:
        """Round 549: settle a standard create whose answer was lost, by
        reading the account back. Addressed like publish (the approval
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
        if not _lost(held):
            return {"status": held.get("status"),
                    "resourceNames": held.get("resource_names") or [],
                    "message": "This approval has no unknown outcome to check."}
        return self._reconcile_held(slug, ref, snap, doc_id, held)

    def _reconcile_held(self, slug, ref, snap, doc_id, held) -> dict:
        """Round 549: the evidence rules of the Studio read back. Round 550:
        they live in create_readback.settle_lost_create, shared with the
        Performance Max publish."""
        client = self._pmax._client(slug)  # noqa: SLF001 - one client reader
        return _readback().settle_lost_create(
            db=self._db(), ref=ref, snap=snap, held=held, slug=slug,
            approval_id=doc_id,
            client=client, denied=Denied,
            search=lambda account, query: self._search(client, account, query),
            open_launch=lambda record: _open_launch(
                self._db, slug, str(record.get("actor") or ""), record,
                doc_id, "standard", client))

    def _search(self, client, customer_id, query) -> list:
        return _readback().gads_search(client, customer_id, query)


def _readback():
    try:
        import create_readback as _module
    except ImportError:  # pragma: no cover - package layout
        from portal import create_readback as _module
    return _module


def _lost(held) -> bool:
    """Round 549: an approval whose send lost its answer (Round 550: shared
    as create_readback.is_lost)."""
    return _readback().is_lost(held)


def _unknown_view(held) -> dict:
    """Round 549: what the read back judges (Round 550: shared as
    create_readback.unknown_view)."""
    return _readback().unknown_view(held)


def _channel_type(operations, fallback) -> str:
    """Round 549: the advertising channel type the compiled operations
    create, read from the campaign create itself; the builder's type when
    no campaign create is in the batch."""
    for op in operations or ():
        create = ((op or {}).get("campaignOperation") or {}).get("create") or {}
        if create.get("advertisingChannelType"):
            return str(create["advertisingChannelType"])
    return str(fallback or "")


def _open_launch(db_of, slug, actor, record, approval_id, source, client) -> None:
    """Round 543: the launch follow up for a created campaign. db_of is
    called inside the guard, so even the store's lookup cannot reach the
    reply. Never raises."""
    try:
        db = db_of()
        try:
            import loop_launch as _launch
        except ImportError:  # pragma: no cover - package layout
            from portal import loop_launch as _launch
        _launch.on_launch(db, slug, actor, record, approval_id=approval_id, source=source, client=client)
    except Exception:  # noqa: BLE001 - the campaign exists; the producer backstops
        pass
