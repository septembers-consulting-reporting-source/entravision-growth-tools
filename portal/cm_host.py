"""Round 783: the host services a campaign management module takes.

Survey round 6, patch 1 (risk R2, no behaviour change). The first wave
modules (tests/test_cm_fence.py) reach sideways into the host. Before this
round create_readback and lost_answers imported src (auth, config,
accounts, load_bq, write.audit), requests and google.cloud directly. A
module switched to the host object asks it instead, so it can later move
into a lift out campaign_management package without the host coming along.

`HostServices` is that object's contract. search, write_log,
read_write_log, google_headers (through search) and write_refusal are thin
delegates to exactly the functions those two modules called before round
783. db, account_id, settings and meta_token are contract members not used
yet by either module: thin delegates to the host functions the other first
wave modules call (studio_host._db and _account_id, src.config,
src.auth.meta_token), for the modules switched next. Every import happens
at call time, as the modules did, so a test that patches src.auth,
src.config, src.write.audit, src.load_bq or requests still reaches the same
code.
StudioHost (studio_host.py) is a HostServices; a caller that passes no host
gets `default_host()`, built from the same functions. This module lives
outside the first wave on purpose: it is the host side of the seam.

Round 791 (survey round 6, patch 2): loop_from_manage and close_row are
thin delegates to loop_hooks.from_manage and negative_review.close_row,
imported at call time, for land_pass. A host that is not a HostServices
(the app module in production) gets the default host.

Round 806 (survey round 6, patch 3): for manage_actions, `studio` (the
studio_host module itself: StudioDenied, _db, _gads_search, _account_id,
which msads_change also takes whole), loop_origin (loop_hooks.origin),
msads_change (msads_change.change) and the negative review members
find_negative, note_applied, review_lost_why, read_back_words, adopt_lost,
review_said, review_next_check and review_absent_wait (negative_review's
functions of those names and its ABSENT_WAIT). Each imports at call time,
flat spelling first, then portal., as manage_actions did.

Round 858 (survey round 6, patch 4, the last module): for lost_answers,
`loops` (the follow up engine's module itself: list_loops, get, mutate,
find_change and the helpers it already used; the engine stays in the host,
survey 4.3) and forget_lost_try (pmax_host.forget_lost_try, unchanged). Each
imports at call time, flat spelling first, then portal., as lost_answers did.
"""
from __future__ import annotations


class HostServices:
    """What a first wave module may ask of its host."""

    def db(self):
        """The Firestore client (studio_host._db, src.store.db)."""
        from src import store
        return store.db()

    def search(self, client: dict, customer_id: str, query: str, timeout=(4, 12)):
        """One Google Ads search against this account, the call
        create_readback.gads_search made: the answer's body as sent (the
        caller judges whether it is whole). Raises on any failure."""
        import requests

        from src import config
        url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
               f"/customers/{customer_id}/googleAds:search")
        response = requests.post(url, headers=self.google_headers(client),
                                 json={"query": query}, timeout=timeout)
        response.raise_for_status()
        return response.json()

    def account_id(self, client: dict) -> str:
        """The client's Google Ads account, digits only (studio_host._account_id)."""
        import re
        return re.sub(r"\D", "", str((client or {}).get("gads_customer_id") or ""))

    def settings(self):
        """The host's settings (the src.config module)."""
        from src import config
        return config

    def write_log(self, **row) -> None:
        """Record one write_log row (src.write.audit.record)."""
        from src.write import audit
        return audit.record(**row)

    def read_write_log(self, slug: str, action: str = "", customer_id: str = "", run_id: str = "") -> list:
        """write_log rows that can settle or keep open a lost write: every row
        under the run ids that have an UNKNOWN row for this action and customer
        (or under this run id), plus the rows the warehouse could not take yet
        (kept in write_audit_outbox, replayed by the Brain). Raises when either
        cannot be read: an unread log is never read as "nothing lost".
        (Moved here unchanged from lost_answers._bq_rows, round 783.)"""
        from google.cloud import bigquery

        from src import config, load_bq
        from src.write import audit
        table = f"`{config.GCP_PROJECT}.{config.BQ_DATASET}.{audit.TABLE}`"
        params = [bigquery.ScalarQueryParameter("slug", "STRING", slug)]
        if run_id:
            inner = "run_id=@run"
            params.append(bigquery.ScalarQueryParameter("run", "STRING", run_id))
        else:
            inner = "action=@action AND customer_id=@cust AND status='UNKNOWN'"
            params += [bigquery.ScalarQueryParameter("action", "STRING", action),
                       bigquery.ScalarQueryParameter("cust", "STRING", customer_id)]
        sql = (f"SELECT run_id, action, customer_id, status, payload, actor, message, CAST(ts AS STRING) AS ts "
               f"FROM {table} WHERE client_slug=@slug AND run_id IN "
               f"(SELECT run_id FROM {table} WHERE client_slug=@slug AND {inner}) ORDER BY ts LIMIT 2000")
        job = load_bq.bq().query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params))
        rows = [dict(r.items()) for r in job.result(timeout=30)]
        # Round 779 (audit PORTAL33-10): only this client's kept rows are read,
        # not the whole outbox of every client. The Python check stays as a
        # second guard. A store that cannot run the query raises, and an unread
        # log is never read as "nothing lost".
        kept = audit._db().collection(audit.OUTBOX).where("row.client_slug", "==", slug)  # noqa: SLF001
        for snap in kept.stream():
            row = (snap.to_dict() or {}).get("row") or {}
            if row.get("client_slug") == slug:
                rows.append(dict(row))
        return rows

    def google_headers(self, client: dict) -> dict:
        """Google Ads request headers for this client (src.auth.google_ads_headers)."""
        from src import auth
        return auth.google_ads_headers(client)

    def meta_token(self, client: dict) -> str:
        """This client's Meta token (src.auth.meta_token)."""
        from src import auth
        return auth.meta_token(client)

    def loop_from_manage(self, host, slug: str, actor: str, held: dict, result: dict, approval_id: str, **kw):
        """Round 791 (survey round 6, patch 2): record an applied Manage change
        on its loop (loop_hooks.from_manage, unchanged; `host` is passed through
        as the caller gave it). Returns what from_manage returns."""
        try:
            import loop_hooks as LH
        except ImportError:  # pragma: no cover
            from portal import loop_hooks as LH
        return LH.from_manage(host, slug, actor, held, result, approval_id, **kw)

    def close_row(self, *args, **kw):
        """Round 791: the closing write log row when a read settles a lost
        write (negative_review.close_row, unchanged)."""
        try:
            import negative_review as NR
        except ImportError:  # pragma: no cover
            from portal import negative_review as NR
        return NR.close_row(*args, **kw)

    # Round 806 (survey round 6, patch 3): what manage_actions takes.
    def studio(self):
        """The studio services manage_actions uses (StudioDenied, _db,
        _gads_search, _account_id): the studio_host module, imported at call
        time. msads_change receives it whole, as before."""
        return _studio_host()

    def loop_origin(self, value):
        """The follow up a change came from, checked (loop_hooks.origin)."""
        return _loop_hooks().origin(value)

    def msads_change(self, host, studio, slug, actor, client, value):
        """A Microsoft plan's prepare or apply (msads_change.change, unchanged)."""
        return _msads_change().change(host, studio, slug, actor, client, value)

    def find_negative(self, search, client, plan):
        """negative_review.find_negative, unchanged."""
        return _negative_review().find_negative(search, client, plan)

    def manage_conversions_why(self, search, client, plan, confirm):
        """Round 1026 (circles audit Dec 5, rank 3): negative_review
        .manage_conversions_why, unchanged."""
        return _negative_review().manage_conversions_why(search, client, plan, confirm)

    def note_applied(self, *args, **kw):
        """negative_review.note_applied, unchanged."""
        return _negative_review().note_applied(*args, **kw)

    def review_lost_why(self, *args, **kw):
        """negative_review.lost_why, unchanged."""
        return _negative_review().lost_why(*args, **kw)

    def read_back_words(self, before):
        """negative_review.read_back_words, unchanged."""
        return _negative_review().read_back_words(before)

    def adopt_lost(self, *args, **kw):
        """negative_review.adopt_lost, unchanged."""
        return _negative_review().adopt_lost(*args, **kw)

    def review_said(self, at):
        """negative_review.said, unchanged."""
        return _negative_review().said(at)

    def review_next_check(self, item, now):
        """negative_review.next_check, unchanged."""
        return _negative_review().next_check(item, now)

    def review_absent_wait(self):
        """negative_review.ABSENT_WAIT, read when asked."""
        return _negative_review().ABSENT_WAIT

    # Round 858 (survey round 6, patch 4): what lost_answers takes.
    def loops(self):
        """The follow up engine lost_answers reads and writes (list_loops, get,
        mutate, find_change, UNCERTAIN_ATTEMPTS and its schedule helpers): the
        loops module, imported at call time. The engine stays in the host."""
        return _loops()

    def forget_lost_try(self, db, slug, rows, run_id, present=False):
        """pmax_host.forget_lost_try, unchanged (read from the module when asked,
        so a patch on pmax_host still reaches it)."""
        return _pmax_host().forget_lost_try(db, slug, rows, run_id, present)

    def client(self, slug: str):
        """Round 845 (survey round 9, the host's side): the flat client record for this slug, or
        None, for campaign_management.build.accept. The base host has no client source, so it
        raises; StudioHost answers from the app's own client read."""
        raise NotImplementedError("this host has no client source")

    def validate_operations(self, client: dict, customer_id: str, operations) -> list:
        """Round 846 (survey round 9, the host's side part 2): Google's validate only check of a
        compiled build for campaign_management.build.accept (cm_validate.validate): one
        googleAds:mutate with validateOnly true, which creates nothing, as this client's own Google
        sign in (google_headers) at the app's API version. Returns findings ([] when Google found
        nothing); raises cm_validate.ValidateError when the check did not happen, so the entry keeps
        nothing. It never sends."""
        import requests

        from src import config
        try:
            import cm_validate
        except ImportError:  # pragma: no cover
            from portal import cm_validate
        return cm_validate.validate(client, customer_id, operations, headers=self.google_headers,
                                    version=config.GADS_API_VERSION, post=requests.post)

    def build_readback(self, client: dict, customer_id: str, operations, returned) -> dict:
        """Round 851 (survey round 10 part 2a): what a build's create left in the account, read back
        for campaign_management.build.readback.findings: {resource name: fields in snake case}. One
        search per readback.queries (exactly the resources Google answered, every field the creates
        set, at most 100 names each) through this host's own search, as this client's Google sign in.
        Searches only; it never sends. Raises when any search fails or its answer is not whole (not an
        object, results not a list, or a next page), so the caller passes None to findings, which
        blocks. A name readback.queries refuses raises ValueError before any search."""
        try:
            from campaign_management.build import readback as _rb
        except ImportError:  # pragma: no cover
            from portal.campaign_management.build import readback as _rb
        out = {}
        for kind, query in _rb.queries(customer_id, operations, returned):
            body = self.search(client, customer_id, query, timeout=(4, 30))
            if not isinstance(body, dict) or not isinstance(body.get("results", []), list) \
                    or body.get("nextPageToken"):
                raise ValueError("the read back answer is not whole")
            out.update(_rb.rows(kind, body.get("results", [])))
        return out

    def write_refusal(self, client: dict, platform: str, account: str = "") -> str:
        """Why this client may not write to (or read live) this platform here,
        or "" (src.accounts.write_refusal)."""
        from src import accounts
        if account:
            return accounts.write_refusal(client, platform, account)
        return accounts.write_refusal(client, platform)


def _studio_host():
    try:
        import studio_host
    except ImportError:  # pragma: no cover
        from portal import studio_host
    return studio_host


def _loop_hooks():
    try:
        import loop_hooks
    except ImportError:  # pragma: no cover
        from portal import loop_hooks
    return loop_hooks


def _msads_change():
    try:
        import msads_change
    except ImportError:  # pragma: no cover
        from portal import msads_change
    return msads_change


def _loops():
    try:
        import loops
    except ImportError:  # pragma: no cover
        from portal import loops
    return loops


def _pmax_host():
    try:
        import pmax_host
    except ImportError:  # pragma: no cover
        from portal import pmax_host
    return pmax_host


def _negative_review():
    try:
        import negative_review
    except ImportError:  # pragma: no cover
        from portal import negative_review
    return negative_review


def default_host() -> HostServices:
    """The host a module uses when its caller passes none."""
    return HostServices()
