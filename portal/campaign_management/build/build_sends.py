"""Round 856 (campaign management survey, round 10 part 2b; contract review/round853/PART2B-CONTRACT.md): the
send state of a drafted build, pure. Standard library only (and the package's own build_sets rules).

A build is sent at most once. Its send state lives in its own document,
`clients/<slug>/build_sends/<build_id>`, never on the build set (review R840-T6), so every build set kept
before stays readable and its `state` stays `drafted`.

    claim(db, slug, build_id, *, customer_id, run_id, actor, document_digest, now=None) -> record
    finish(db, slug, build_id, *, run_id, state, names=(), codes=(), messages=(), now=None) -> record
    read(db, slug, build_id) -> record or None
    open_on_account(db, slug, customer_id) -> [open records]
    resolvable(record, now=None) -> bool
    resolve(db, slug, build_id, *, by, note, found, campaigns=(), now=None) -> (record, the record before)

The claim is the store's create that refuses an existing document (build_sets' TAKEN names), and it is the
only claim: two sends racing on one build make one `sending` record, and the other is refused (`Taken`)
before anything is sent. Nothing here ever replaces a claim with a new one, so a build that was sent, refused
by Google or lost its answer is never sent again from this record.

States: `sending` (claimed, the mutate may be on its way), `done` (Google created every item and the read
back matched), `rejected` (nothing was created), `unknown` (no clear answer, or the read back did not
match or could not be read) and `resolved` (a person checked the account in Google Ads after an unknown
send). `sending` and `unknown` are open: they lock the account for build sends until a person resolves
them, timed from the start as the estimator's send log does (RESOLVE_AFTER).
"""
import datetime
import json
import re

from . import build_sets as _sets

SCHEMA = "build_send"
VERSION = 1
COLLECTION = "build_sends"
STATES = ("sending", "done", "rejected", "unknown", "resolved")
OPEN = ("sending", "unknown")
FINISHED = ("done", "rejected", "unknown")
FOUND = ("nothing", "created")
RESOLVE_AFTER = 600   # seconds from the start, the estimator's lms_send.RESOLVE_AFTER
CAMPAIGNS_MAX = 50   # round 984: campaign ids a person may record, loop_launch.BUILD_LAUNCH_MAX
CAMPAIGN_ID_RE = re.compile(r"[1-9][0-9]{0,19}")   # review N984-3: Google never gives 0 or a leading zero
RUN_RE = re.compile(r"[a-z0-9_]{8,40}")
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
NAMES_MAX = 20000
LIST_MAX = 20
TEXT_MAX = 300
KEYS = frozenset({"schema", "version", "build_id", "client_slug", "customer_id", "run_id", "state",
                  "document_digest", "started_by", "started_at", "finished_at", "names_json", "codes", "messages",
                  "resolved_by", "resolved_at", "note", "found"})


class BuildSendError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Taken(BuildSendError):
    def __init__(self):
        super().__init__("build_send_taken", "This build was already sent or is being sent, so nothing was sent.")


def _iso(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        raise BuildSendError("bad_time", "The time must carry its zone.")
    return now.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _plain(v, most=TEXT_MAX):
    return "".join(c for c in str(v or "") if c not in _sets.HIDDEN_CHARS)[:most]


def _ref(db, slug, build_id):
    return (db.collection("clients").document(_sets.checked_slug(slug)).collection(COLLECTION)
            .document(_sets.checked_build_id(build_id)))


def readable(rec, slug, build_id=None):
    """The record when it is a whole build send of this client (and build id), else None. Never raises."""
    try:
        if not isinstance(rec, dict) or set(rec) != KEYS or rec["schema"] != SCHEMA or rec["version"] != VERSION:
            return None
        if rec["client_slug"] != slug or rec["state"] not in STATES:
            return None
        if not _sets.BUILD_ID_RE.fullmatch(str(rec["build_id"])) or (build_id is not None and rec["build_id"] != build_id):
            return None
        if not _sets.CUSTOMER_RE.fullmatch(str(rec["customer_id"])) or not RUN_RE.fullmatch(str(rec["run_id"])):
            return None
        if not isinstance(rec["names_json"], str) or not isinstance(json.loads(rec["names_json"]), list):
            return None
        if not isinstance(rec["codes"], list) or not isinstance(rec["messages"], list):
            return None
        return rec
    except Exception:  # noqa: BLE001 - an odd stored record is unreadable, never a crash
        return None


def claim(db, slug, build_id, *, customer_id, run_id, actor, document_digest, now=None):
    """Create the `sending` record. Raises Taken when any record is there already (the only claim); a
    store failure reaches the caller and nothing is sent."""
    slug = _sets.checked_slug(slug)
    build_id = _sets.checked_build_id(build_id)
    if not _sets.CUSTOMER_RE.fullmatch(str(customer_id or "")):
        raise BuildSendError("bad_customer", "The account is not a Google Ads account id.")
    if not RUN_RE.fullmatch(str(run_id or "")):
        raise BuildSendError("bad_run", "The run id is not one.")
    if not DIGEST_RE.fullmatch(str(document_digest or "")):
        raise BuildSendError("bad_digest", "The build document digest is not one.")
    rec = {"schema": SCHEMA, "version": VERSION, "build_id": build_id, "client_slug": slug,
           "customer_id": customer_id, "run_id": run_id, "state": "sending", "document_digest": document_digest,
           "started_by": _sets.checked_actor(actor), "started_at": _iso(now), "finished_at": "",
           "names_json": "[]", "codes": [], "messages": [], "resolved_by": "", "resolved_at": "", "note": "",
           "found": ""}
    try:
        _ref(db, slug, build_id).create(rec)
    except Exception as exc:  # noqa: BLE001 - only a taken document is a refusal; the rest is the store's
        if type(exc).__name__ in _sets.TAKEN:
            raise Taken() from None
        raise
    return rec


def _read_snap(db, slug, build_id):
    """(record or None, snapshot). An unreadable record raises."""
    snap = _ref(db, slug, build_id).get()
    if not snap.exists:
        return None, snap
    rec = readable(snap.to_dict(), slug, build_id)
    if rec is None:
        raise BuildSendError("build_send_unreadable", "This build's send record cannot be read.")
    return rec, snap


def read(db, slug, build_id):
    """The build send, or None when there is none. An unreadable record raises."""
    return _read_snap(db, slug, build_id)[0]


def _update_held(db, slug, build_id, snap, fields):
    """Round 984 (review N984-2): write `fields` only if the record is still the one just read (the
    store's last update time as a precondition), so a late answer and a person's resolve can never both
    land. A store without write options is written as before."""
    stamp = getattr(snap, "update_time", None)
    opt = getattr(db, "write_option", None)
    ref = _ref(db, slug, build_id)
    if stamp is None or not callable(opt):
        ref.update(fields)
        return
    try:
        ref.update(fields, option=opt(last_update_time=stamp))
    except Exception as exc:  # noqa: BLE001 - only a lost precondition is ours to name
        if type(exc).__name__ in ("FailedPrecondition", "NotFound"):
            raise BuildSendError("build_send_changed", "This send changed while it was being recorded; "
                                                       "open it again.") from None
        raise


def finish(db, slug, build_id, *, run_id, state, names=(), codes=(), messages=(), now=None):
    """Record the answer on this run's own `sending` record (done, rejected or unknown)."""
    if state not in FINISHED:
        raise BuildSendError("bad_state", "A send finishes done, rejected or unknown.")
    rec, snap = _read_snap(db, slug, build_id)
    if rec is None or rec["state"] != "sending" or rec["run_id"] != run_id:
        raise BuildSendError("build_send_not_ours", "This send's record is not the one this run claimed.")
    names = [str(n) for n in names][:NAMES_MAX] if state == "done" else []
    fields = {"state": state, "finished_at": _iso(now), "names_json": json.dumps(names, separators=(",", ":")),
              "codes": [c for c in (str(x) for x in codes) if CODE_RE.fullmatch(c)][:LIST_MAX],
              "messages": [_plain(m) for m in messages if m][:LIST_MAX]}
    _update_held(db, slug, build_id, snap, fields)
    return dict(rec, **fields)


def open_on_account(db, slug, customer_id):
    """This client's open build sends (sending or unknown) on this account. A store failure raises; an
    unreadable record on the account counts as open (fail closed)."""
    slug = _sets.checked_slug(slug)
    out = []
    col = db.collection("clients").document(slug).collection(COLLECTION)
    for snap in col.where("customer_id", "==", str(customer_id)).stream():
        rec = readable(snap.to_dict(), slug)
        if rec is None or rec["state"] in OPEN:
            out.append(rec or {"state": "unknown", "build_id": str(getattr(snap, "id", "")), "started_at": ""})
    return out


def _older_than(at, seconds, now=None):
    try:
        t = datetime.datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        cur = now or datetime.datetime.now(datetime.timezone.utc)
        return t.tzinfo is not None and (cur - t).total_seconds() >= seconds
    except (ValueError, TypeError):
        return True   # an unreadable time cannot hold the lock for good


def resolvable(rec, now=None):
    """True when the send is open and started at least RESOLVE_AFTER ago, so no answer can still come."""
    return isinstance(rec, dict) and rec.get("state") in OPEN and _older_than(rec.get("started_at"), RESOLVE_AFTER, now)


def campaign_ids(text):
    """Round 984 (circles audit Nov 28, Ready 4): the campaign ids a person typed after an unclear send,
    split on commas, spaces or new lines, each 1 to 20 digits, distinct, in the order typed. Anything else
    in the text raises; so does more than CAMPAIGNS_MAX."""
    raw = text if isinstance(text, (list, tuple)) else str(text or "").replace(",", " ").split()
    out = []
    for part in raw:
        part = str(part).strip()
        if not CAMPAIGN_ID_RE.fullmatch(part):
            raise BuildSendError("bad_campaigns", "Campaign ids are numbers only, as Google Ads shows them.")
        if part not in out:
            out.append(part)
    if len(out) > CAMPAIGNS_MAX:
        raise BuildSendError("bad_campaigns", f"Record at most {CAMPAIGNS_MAX} campaign ids.")
    return out


def resolve(db, slug, build_id, *, by, note, found, campaigns=(), now=None):
    """A person checked the account in Google Ads after an open send: it becomes `resolved`, which unlocks
    the account for build sends. Never sends anything; never while an answer could still come.

    Round 984 (circles audit Nov 28, Ready 4): when the campaign is there (`created`) the person records
    the campaign ids they see, at least one. They are kept as this account's campaign resource names in
    names_json, so the build's launch follow up opens (loop_launch.build_launch) as it does for a done
    send. finished_at becomes the resolve time (when it closed), so the launch producer's lookback reaches
    it. `nothing` records no names. The write holds only if the record is still the one read."""
    who = _sets.checked_actor(by)
    if found not in FOUND:
        raise BuildSendError("bad_found", "Say whether the campaign is in the account.")
    note = _plain(note)
    if not note:
        raise BuildSendError("no_note", "Say what you found in Google Ads.")
    ids = campaign_ids(campaigns) if found == "created" else []
    if found == "created" and not ids:
        raise BuildSendError("no_campaigns", "Add the id of each campaign you see, so its launch is followed.")
    rec, snap = _read_snap(db, slug, build_id)
    if rec is None or rec["state"] not in OPEN:
        raise BuildSendError("nothing_to_resolve", "This build has no open send to record.")
    if not resolvable(rec, now):
        raise BuildSendError("too_soon", "The send may still be waiting on its answer; try again in a few minutes.")
    at = _iso(now)
    names = [f"customers/{rec['customer_id']}/campaigns/{i}" for i in ids]
    # Review N984-1: finished_at becomes the time it closed, so the launch producer's lookback is counted
    # from the resolve, however long the send stayed unclear.
    fields = {"state": "resolved", "resolved_by": who, "resolved_at": at, "note": note, "found": found,
              "names_json": json.dumps(names, separators=(",", ":")), "finished_at": at}
    _update_held(db, slug, build_id, snap, fields)
    return dict(rec, **fields), rec
