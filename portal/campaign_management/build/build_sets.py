"""Round 840 (campaign management survey, round 9 part 1; the owner's decisions of Nov 15, D1, D2 and Q1):
the durable build set, keyed by the caller's idempotency key. Pure, standard library only; no route
calls it yet and nothing here sends.

A build set is what `accept_build_document` (survey 4.5, round 9 part 2) keeps for a build that waits
for a person: the checked document, its drafts, its checks and its preview, under
`clients/<slug>/build_sets/<build_id>`. Today's approvals live ten minutes, which is right for a send
and wrong for a build that waits, so the build set is its own durable record, modelled on
`negative_batches`.

The idempotency key. `build_id = "b_" + sha256("build_set", slug, key)[:20]`, so the same key on the
same client always names the same document, and the store's create that refuses an existing document
is the only claim: two callers racing with one key make one build set. A second call with the same key
and the same document returns the stored build set and runs nothing (`make` is not called). The same
key with a different document is refused (`KeyReused`), never overwritten. The same key on two clients
names two different build sets, so one client's key can never reach another's record.

Tenancy. The path holds the client, and a document whose `account.client_slug` names another client is
refused before anything is read or written. Every record read back is checked again: its schema, its
build id, its client, the digest of its key and the digest of its document must all match, or it is
unreadable and nothing uses it (fail closed).

    open_build(db, slug, key, document, actor, make, now=None) -> (record, created)
    get(db, slug, build_id) -> record or None
    recent(db, slug, limit=20) -> [summary rows], newest first
    document_of(record) -> the stored document (its digest checked)
    summary(record) -> a list row
    entry_result(record, account_name="") -> the entry's answer, survey 4.5

`make(document)` is the caller's work for a new build set (in part 2: check, compile, ask Google to
validate). It returns {"state", "drafts", "checks", "preview"}, checked here before anything is written:
a "drafted" build has no blocking check and at least one draft; a "refused" build has at least one
blocking check. Checks use the estimator's finding shape (`level`, `code`, `message`, `where`).

What the store must offer (the contract a host's `db()` keeps, with
portal/lms_estimate/tests/fake_documents.py as the reference fake): `collection(name).document(id)`,
`document.collection(name)`, `document.get()` answering a snapshot with `exists` and `to_dict()`,
`document.create(data)` raising an exception named AlreadyExists, Conflict or Exists when the document
is there, and `collection.order_by(field, direction="DESCENDING").limit(n).stream()`. A store failure is
never swallowed: it reaches the caller and nothing is claimed.

Round 840 review notes, kept in the design:
- The document must name this client (`account.client_slug`), and a record reads back only when its
  document names its client and its customer id is the document's (R840-S1, S2).
- A document over DOCUMENT_MAX_BYTES is refused before `make` runs, so part 2 never asks Google to
  validate a build that cannot be kept (R840-T2). Two callers racing with one key may each run `make`
  once; only one record is kept.
- `make` must raise on a temporary failure (Google or the network down). What it returns is kept under
  the key for good, so a "refused" answer for an outage would come back on every retry (R840-T8).
- The canonical text is the document's JSON as sent: 1 and 1.0 are different documents, so a caller
  retrying a key sends the same JSON (R840-T9).
- Every stored text is plain text with no control, zero width or direction characters; a tagged address
  is an https address the document check would accept. A page shows every field escaped and links only
  a checked address (R840-S3).
- Send state (approved, sending, applied, unknown) lives in its own documents in round 10, never on
  this record, so every build set kept now stays readable (R840-T6). The review page reads a list
  with a field mask when the store offers one (R840-T5) and pages with `start_after(snapshot)`, which
  carries the document id as the tiebreaker (R840-T4).
"""
import datetime
import hashlib
import json
import re

from . import document as _document

SCHEMA = "build_set"
VERSION = 1
COLLECTION = "build_sets"
STATES = ("drafted", "refused")
MAKE_KEYS = frozenset({"state", "drafts", "checks", "preview"})
RECORD_KEYS = frozenset({"schema", "version", "build_id", "client_slug", "customer_id", "key_digest",
                         "document_digest", "document_json", "source", "state", "drafts", "checks", "preview",
                         "created_by", "created_at"})

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")   # 8 to 128 characters
BUILD_ID_RE = re.compile(r"b_[0-9a-f]{20}")
CUSTOMER_RE = re.compile(r"[0-9]{10}")
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
DRAFT_ID_RE = re.compile(r"d[1-9][0-9]{0,1}")
ACTOR_MAX = 254
CHECKS_MAX = _document.FINDINGS_MAX
DRAFTS_MAX = 20
DRAFT_KINDS = ("campaign", "assets")
TEXT_MAX = 300
MESSAGE_MAX = 500
WHERE_MAX = 200
PREVIEW_LINES_MAX = 200
PREVIEW_COUNTS_MAX = 30
TAGGED_URLS_MAX = 500
URL_MAX = _document.URL_MAX
COUNT_MAX = 10**9
RECORD_MAX_BYTES = 900_000     # under Firestore's 1 MiB with room for its own overhead
DOCUMENT_MAX_BYTES = 600_000   # review R840-T2: refused before make runs
HIDDEN_CHARS = frozenset(chr(c) for c in (*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0), 0x200B, 0x200C, 0x200D,
                                          0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A),
                                          0xFEFF))
LIST_MAX = 50
CLAIM_TRIES = 4
TAKEN = ("AlreadyExists", "Conflict", "Exists")


class BuildSetError(ValueError):
    """A plain words refusal; `code` names it for the caller's finding."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class KeyReused(BuildSetError):
    def __init__(self):
        super().__init__("idempotency_key_reused",
                         "This idempotency key already names a different build document for this client, "
                         "so nothing was stored. Use a new key for a new build.")


def checked_slug(slug):
    s = slug if isinstance(slug, str) else ""
    if not SLUG_RE.fullmatch(s):
        raise BuildSetError("bad_client", "The client is not a client id.")
    return s


def checked_key(key):
    k = key if isinstance(key, str) else ""
    if not KEY_RE.fullmatch(k):
        raise BuildSetError("bad_idempotency_key",
                            "The idempotency key must be 8 to 128 letters, digits, dots, colons, dashes or "
                            "underscores, starting with a letter or digit.")
    return k


def checked_build_id(value):
    b = value if isinstance(value, str) else ""
    if not BUILD_ID_RE.fullmatch(b):
        raise BuildSetError("bad_build_id", "That is not a build id.")
    return b


def checked_actor(actor):
    a = actor if isinstance(actor, str) else ""
    if not a or len(a) > ACTOR_MAX or "@" not in a or any(c.isspace() or c in HIDDEN_CHARS for c in a):
        raise BuildSetError("bad_actor", "A build is drafted only by a signed in person.")
    return a.lower()


def _sha(*parts):
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def build_id(slug, key):
    """The build id the key names on this client: the same key, the same client, the same id."""
    return "b_" + _sha(SCHEMA, checked_slug(slug), checked_key(key))[:20]


def key_digest(slug, key):
    return _sha("key", checked_slug(slug), checked_key(key))


def canonical(document):
    """The document as one canonical JSON text (keys sorted, no spaces), from its plain copy."""
    try:
        plain = _document.plain_copy(document)
        return json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except ValueError as exc:   # not plain data, or a number JSON cannot hold (NaN, infinity)
        raise BuildSetError("doc_unreadable", "The build document is not plain data, so nothing was stored.") from exc


def document_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _account_of(plain):
    a = plain.get("account") if isinstance(plain, dict) else None
    return a if isinstance(a, dict) else {}


def _refs(db, slug):
    return db.collection("clients").document(slug).collection(COLLECTION)


def _iso(now):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        raise BuildSetError("bad_time", "The time must carry its zone.")
    return now.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _text(v, most, what, empty=False):
    if not isinstance(v, str) or (not v and not empty) or len(v) > most or any(c in HIDDEN_CHARS for c in v):
        raise BuildSetError("bad_build_set", f"The build set's {what} is not plain text of at most {most} characters.")
    return v


def _plain(v):
    """Text from the caller's document with hidden characters taken out (review R840-S3)."""
    return "".join(c for c in v if c not in HIDDEN_CHARS)[:TEXT_MAX]


def _count(v, what):
    if type(v) is not int or not 0 <= v <= COUNT_MAX:
        raise BuildSetError("bad_build_set", f"The build set's {what} is not a whole number.")
    return v


def _checks(v):
    if not isinstance(v, list) or len(v) > CHECKS_MAX:
        raise BuildSetError("bad_build_set", f"A build set keeps at most {CHECKS_MAX} checks.")
    out = []
    for f in v:
        if not isinstance(f, dict) or set(f) != {"level", "code", "message", "where"}:
            raise BuildSetError("bad_build_set", "A check has level, code, message and where, and nothing else.")
        if f["level"] not in ("block", "warn") or not isinstance(f["code"], str) or not CODE_RE.fullmatch(f["code"]):
            raise BuildSetError("bad_build_set", "A check's level is block or warn and its code is a short name.")
        out.append({"level": f["level"], "code": f["code"], "message": _text(f["message"], MESSAGE_MAX, "check message"),
                    "where": _text(f["where"], WHERE_MAX, "check place", empty=True)})
    return out


def _drafts(v):
    if not isinstance(v, list) or len(v) > DRAFTS_MAX:
        raise BuildSetError("bad_build_set", f"A build set keeps at most {DRAFTS_MAX} drafts.")
    out, seen = [], set()
    for d in v:
        if not isinstance(d, dict) or not {"draft_id", "kind", "summary", "operations", "depends_on",
                                           "validated"} <= set(d) <= {"draft_id", "kind", "summary", "operations",
                                                                       "depends_on", "validated", "why_not"}:
            raise BuildSetError("bad_build_set", "A draft has draft_id, kind, summary, operations, depends_on and "
                                                 "validated, and may have why_not.")
        did = d["draft_id"]
        if not isinstance(did, str) or not DRAFT_ID_RE.fullmatch(did) or did in seen:
            raise BuildSetError("bad_build_set", "Each draft has its own id, d1 to d99.")
        deps = d["depends_on"]
        if not isinstance(deps, list) or len(deps) != len(set(map(str, deps))) or any(x not in seen for x in deps):
            raise BuildSetError("bad_build_set", "A draft depends only on drafts listed before it.")
        if d["kind"] not in DRAFT_KINDS or type(d["validated"]) is not bool:
            raise BuildSetError("bad_build_set", "A draft's kind is campaign or assets, and validated is true or false.")
        if _count(d["operations"], "draft operations") > _document.OPERATIONS_MAX:
            raise BuildSetError("bad_build_set", "A draft holds more operations than Google takes in one request.")
        row = {"draft_id": did, "kind": d["kind"], "summary": _text(d["summary"], TEXT_MAX, "draft summary"),
               "operations": d["operations"], "depends_on": list(deps), "validated": d["validated"]}
        if "why_not" in d:
            row["why_not"] = _text(d["why_not"], TEXT_MAX, "draft note")
        seen.add(did)
        out.append(row)
    return out


def _preview(v):
    if not isinstance(v, dict) or not set(v) <= {"lines", "counts", "tagged_urls"}:
        raise BuildSetError("bad_build_set", "A preview has lines, counts and tagged_urls only.")
    lines = v.get("lines", [])
    counts = v.get("counts", {})
    tagged = v.get("tagged_urls", [])
    if not isinstance(lines, list) or len(lines) > PREVIEW_LINES_MAX:
        raise BuildSetError("bad_build_set", f"A preview has at most {PREVIEW_LINES_MAX} lines.")
    if not isinstance(counts, dict) or len(counts) > PREVIEW_COUNTS_MAX:
        raise BuildSetError("bad_build_set", f"A preview has at most {PREVIEW_COUNTS_MAX} counts.")
    if not isinstance(tagged, list) or len(tagged) > TAGGED_URLS_MAX:
        raise BuildSetError("bad_build_set", f"A preview has at most {TAGGED_URLS_MAX} tagged addresses.")
    out_counts = {}
    for k, n in counts.items():
        if not isinstance(k, str) or not CODE_RE.fullmatch(k):
            raise BuildSetError("bad_build_set", "A preview count is named with a short name.")
        out_counts[k] = _count(n, "preview count")
    out_tagged = []
    for t in tagged:
        if not isinstance(t, dict) or set(t) != {"ad", "url", "tracking_from"}:
            raise BuildSetError("bad_build_set", "A tagged address has ad, url and tracking_from, and nothing else.")
        url = _text(t["url"], URL_MAX, "tagged url")
        if not url.lower().startswith("https://") or not _document.URL_RE.fullmatch(url):
            raise BuildSetError("bad_build_set", "A tagged address is an https address.")
        out_tagged.append({"ad": _text(t["ad"], TEXT_MAX, "tagged ad"), "url": url,
                           "tracking_from": _text(t["tracking_from"], 40, "tracking source")})
    return {"lines": [_text(x, TEXT_MAX, "preview line") for x in lines], "counts": out_counts,
            "tagged_urls": out_tagged}


def checked_made(made):
    """`make`'s answer, checked and copied: {"state", "drafts", "checks", "preview"}."""
    if not isinstance(made, dict) or set(made) != MAKE_KEYS:
        raise BuildSetError("bad_build_set", "A new build set has state, drafts, checks and preview, and nothing else.")
    state = made["state"]
    if state not in STATES:
        raise BuildSetError("bad_build_set", "A new build set is drafted or refused.")
    checks = _checks(made["checks"])
    drafts = _drafts(made["drafts"])
    blocks = sum(1 for f in checks if f["level"] == "block")
    if state == "drafted" and (blocks or not drafts):
        raise BuildSetError("bad_build_set", "A drafted build has no blocking check and at least one draft.")
    if state == "refused" and not blocks:
        raise BuildSetError("bad_build_set", "A refused build names at least one blocking check.")
    return {"state": state, "drafts": drafts, "checks": checks, "preview": _preview(made["preview"])}


def _source(plain):
    s = plain.get("source") if isinstance(plain, dict) else None
    if not isinstance(s, dict):
        return {}
    out = {}
    for k in ("estimate_id", "approved_by", "approved_at"):
        if isinstance(s.get(k), str):
            out[k] = _plain(s[k])
    if type(s.get("version")) is int:
        out["version"] = s["version"]
    return out


def _new_record(slug, key, bid, text, plain, actor, made, now):
    acct = _account_of(plain)
    cid = acct.get("customer_id")
    rec = {
        "schema": SCHEMA, "version": VERSION, "build_id": bid, "client_slug": slug,
        "customer_id": cid if isinstance(cid, str) and CUSTOMER_RE.fullmatch(cid) else "",
        "key_digest": key_digest(slug, key), "document_digest": document_digest(text), "document_json": text,
        "source": _source(plain), "created_by": actor, "created_at": _iso(now),
    }
    rec.update(checked_made(made))
    if len(json.dumps(rec, ensure_ascii=False).encode("utf-8")) > RECORD_MAX_BYTES:
        raise BuildSetError("build_set_too_large", "This build is too large to keep as one build set, so nothing "
                                                   "was stored. Split it into fewer campaigns.")
    return rec


def readable(rec, slug, bid=None, kd=None):
    """The record when it is a whole build set of this client (and of this build id and key digest,
    when given), else None. Never raises."""
    try:
        if not isinstance(rec, dict) or set(rec) != RECORD_KEYS:
            return None
        if rec["schema"] != SCHEMA or type(rec["version"]) is not int or rec["version"] != VERSION \
                or rec["client_slug"] != slug:
            return None
        if not isinstance(rec["build_id"], str) or not BUILD_ID_RE.fullmatch(rec["build_id"]):
            return None
        if bid is not None and rec["build_id"] != bid:
            return None
        if kd is not None and rec["key_digest"] != kd:
            return None
        text = rec["document_json"]
        if not isinstance(text, str) or document_digest(text) != rec["document_digest"]:
            return None
        if checked_made({k: rec[k] for k in MAKE_KEYS}) != {k: rec[k] for k in MAKE_KEYS}:
            return None
        if not (isinstance(rec["customer_id"], str) and (rec["customer_id"] == "" or CUSTOMER_RE.fullmatch(rec["customer_id"]))):
            return None
        if not all(isinstance(rec[k], str) and rec[k] for k in ("created_by", "created_at", "key_digest")):
            return None
        if not isinstance(rec["source"], dict):
            return None
        acct = _account_of(json.loads(text))
        if acct.get("client_slug") != slug:   # review R840-S1: the document names its client
            return None
        cid = acct.get("customer_id")
        if rec["customer_id"] != (cid if isinstance(cid, str) and CUSTOMER_RE.fullmatch(cid) else ""):
            return None   # review R840-S2: the account is the document's
        return rec
    except Exception:  # noqa: BLE001 - an odd stored record is unreadable, never a crash
        return None


def open_build(db, slug, key, document, actor, make, now=None):
    """The build set this key names on this client: (record, created). A new one is made with
    `make(document)` and claimed with the store's create; a stored one with the same document is
    returned as it is and `make` is not called. Raises BuildSetError in plain words (KeyReused for the
    same key with a different document); a store failure reaches the caller."""
    slug = checked_slug(slug)
    key = checked_key(key)
    actor = checked_actor(actor)
    text = canonical(document)
    plain = json.loads(text)
    if len(text.encode("utf-8")) > DOCUMENT_MAX_BYTES:
        raise BuildSetError("build_document_too_large", "This build document is too large to keep, so nothing was "
                                                        "checked or stored. Split it into fewer campaigns.")
    named = _account_of(plain).get("client_slug")
    if named is None:
        raise BuildSetError("doc_no_client", "The build document does not name its client, so nothing was stored.")
    if named != slug:
        raise BuildSetError("doc_other_client", "The build document names another client, so nothing was stored.")
    bid, kd, digest = build_id(slug, key), key_digest(slug, key), document_digest(text)
    ref = _refs(db, slug).document(bid)
    for _ in range(CLAIM_TRIES):
        snap = ref.get()
        if snap.exists:
            held = readable(snap.to_dict(), slug, bid, kd)
            if held is None:
                raise BuildSetError("build_set_unreadable", "The build set this key names cannot be read, so it "
                                                            "was left as it is.")
            if held["document_digest"] != digest:
                raise KeyReused()
            return held, False
        rec = _new_record(slug, key, bid, text, plain, actor, make(json.loads(text)), now)
        try:
            ref.create(rec)
        except Exception as exc:  # noqa: BLE001 - only a lost race is retried; anything else is the store's
            if type(exc).__name__ not in TAKEN:
                raise
            continue
        return rec, True
    raise BuildSetError("build_set_busy", "Another request is drafting this build. Open it in a moment.")


def get(db, slug, build_id_):
    """The client's build set, or None when there is none. An unreadable record raises."""
    slug = checked_slug(slug)
    bid = checked_build_id(build_id_)
    snap = _refs(db, slug).document(bid).get()
    if not snap.exists:
        return None
    rec = readable(snap.to_dict(), slug, bid)
    if rec is None:
        raise BuildSetError("build_set_unreadable", "This build set cannot be read.")
    return rec


def document_of(rec):
    """The stored document, after its digest is checked."""
    text = rec.get("document_json") if isinstance(rec, dict) else None
    if not isinstance(text, str) or document_digest(text) != rec.get("document_digest"):
        raise BuildSetError("build_set_unreadable", "This build set's document does not match its digest.")
    return json.loads(text)


def summary(rec):
    src = rec.get("source") or {}
    counts = (rec.get("preview") or {}).get("counts") or {}
    return {"build_id": rec["build_id"], "state": rec["state"], "customer_id": rec["customer_id"],
            "created_at": rec["created_at"], "created_by": rec["created_by"],
            "estimate_id": src.get("estimate_id", ""), "estimate_version": src.get("version"),
            "campaigns": counts.get("campaigns", 0),
            "blocks": sum(1 for f in rec["checks"] if f["level"] == "block")}


def recent(db, slug, limit=20):
    """The client's newest build sets as summary rows, at most `limit` (1 to LIST_MAX). A record
    that is not a whole build set of this client is left out."""
    slug = checked_slug(slug)
    n = limit if type(limit) is int and 1 <= limit <= LIST_MAX else 20
    rows = []
    for snap in _refs(db, slug).order_by("created_at", direction="DESCENDING").limit(n).stream():
        rec = readable(snap.to_dict(), slug, getattr(snap, "id", None))
        if rec is not None:
            rows.append(summary(rec))
    return rows


def review_url(slug, bid):
    return f"/c/{checked_slug(slug)}/manage/builds/{checked_build_id(bid)}"


def entry_result(rec, account_name=""):
    """The entry's answer (survey 4.5) for a stored build set."""
    return {
        "build_id": rec["build_id"], "state": rec["state"],
        "account": {"client_slug": rec["client_slug"], "customer_id": rec["customer_id"],
                    "name": str(account_name or "")[:TEXT_MAX]},
        "drafts": json.loads(json.dumps(rec["drafts"])),   # review R840-T7: a deep copy
        "checks": json.loads(json.dumps(rec["checks"])),
        "preview": json.loads(json.dumps(rec["preview"])),
        "review_url": review_url(rec["client_slug"], rec["build_id"]),
    }
