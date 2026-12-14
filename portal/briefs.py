"""Immutable creative proposals, scoped under a client. A brief is not an ad change.

Round 132 (L55, L59, L78): a creative test beside the briefs. A test is
created only by a person (new_test refuses the system's own names) from a
brief, a saved hook or a private save, and keeps an immutable snapshot of
what it came from: the hypothesis, the brief, and each source reference.
A source seen in a public library (a competitor's ad, its copy, the dates it
was seen, a ranking) is marked public_signal: context for the idea, never
performance and never part of the test's result. The test's result is read
from its own ads (loop_creative), owned numbers only. Nothing here writes to
an ad account."""
from datetime import datetime, timezone, date
import hashlib
import html
import json
import re

FIELDS = {"message_family": 120, "hypothesis": 2000, "proposed_change": 2000,
          "success_criteria": 2000, "owner": 200, "review_on": 10}


def collection(db, client_collection, slug):
    return db.collection(client_collection).document(slug).collection("creative_briefs")


def prepare(form, slug, actor, evidence=None):
    rid = str(form.get("request_id") or "")
    aid = str(form.get("ad_id") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", rid) or not re.fullmatch(r"[0-9]{1,40}", aid):
        raise ValueError("Invalid brief or ad reference.")
    values = {k: str(form.get(k) or "").strip() for k in FIELDS}
    if any(not v or len(v) > FIELDS[k] for k, v in values.items()):
        raise ValueError("Complete every brief field within the displayed limits.")
    date.fromisoformat(values["review_on"])
    fingerprint = hashlib.sha256(json.dumps([slug, actor, aid, values], sort_keys=True).encode()).hexdigest()
    return {"id": rid, "client_slug": slug, "ad_id": aid, **values, "created_by": actor,
            "created_at": datetime.now(timezone.utc).isoformat(), "state": "proposal",
            "request_fingerprint": fingerprint, "evidence": evidence,
            "evidence_basis": "server report at brief creation" if evidence else "report unavailable"}


def save(ref, record):
    """Create once. Retries return the original; a changed retry cannot rewrite it."""
    doc = ref.document(record["id"])
    try:
        doc.create(record)
    except Exception as error:
        # Do not turn an arbitrary outage into a successful save.
        if type(error).__name__ not in ("AlreadyExists", "Conflict"):
            raise
        old = doc.get().to_dict() or {}
        if old.get("request_fingerprint") != record["request_fingerprint"]:
            raise ValueError("This brief was already saved with different content. Start a new brief.") from error
        return old
    return record


def render(records):
    esc = html.escape
    out = ""
    for r in records:
        def field(k): return esc(str(r.get(k) or ""))
        evidence = json.dumps(r.get("evidence") or {}, indent=2, default=str)
        out += (f"<article class='card ws-brief'><div class='eyebrow'>Proposal · {field('message_family')}</div>"
                f"<h2>Ad {field('ad_id')}</h2><p class='muted'>Owner: {field('owner')} · Review: {field('review_on')}</p>"
                f"<h3>Original hypothesis</h3><p>{field('hypothesis')}</p>"
                f"<h3>Proposed change</h3><p>{field('proposed_change')}</p>"
                f"<h3>Review criteria</h3><p>{field('success_criteria')}</p>"
                f"<details><summary>Evidence saved with this brief</summary><p>{field('evidence_basis')}</p>"
                f"<pre>{esc(evidence)}</pre></details><p class='muted'>Created by {field('created_by')} at {field('created_at')}. "
                "This proposal has not changed delivery or paused an ad.</p></article>")
    return out or "<div class='card'><h2>No saved briefs yet</h2><p>Open a creative and choose Create variant brief.</p></div>"


def render_form(slug, token, aid, rid, values=None):
    esc = lambda value: html.escape(str(value), quote=True)
    values = values or {}
    controls = ""
    for name, label in [("message_family", "Message family"), ("hypothesis", "Original hypothesis"),
                        ("proposed_change", "One proposed change"), ("success_criteria", "What the review will measure"),
                        ("owner", "Owner"), ("review_on", "Review date")]:
        limit = FIELDS[name]
        value = esc(values.get(name) or "")
        control = (f"<textarea name='{name}' maxlength='{limit}' required rows='3'>{value}</textarea>" if limit > 200 else
                   f"<input name='{name}' type='{'date' if name == 'review_on' else 'text'}' maxlength='{limit}' value='{value}' required>")
        controls += f"<label>{label}{control}</label>"
    return (f"<form class='card ws-brief-form' method='post' action='/c/{esc(slug)}/creative-briefs'>"
            f"<h2>New variant brief · ad {esc(aid)}</h2>"
            "<p>Keep the message and change one thing. The report evidence is captured when you save.</p>"
            f"<input type='hidden' name='t' value='{esc(token)}'>"
            f"<input type='hidden' name='request_id' value='{esc(rid)}'>"
            f"<input type='hidden' name='ad_id' value='{esc(aid)}'>"
            + controls + "<button class='btn' type='submit'>Save proposal</button></form>")


# ------------------------------------------------------------------ round 132: creative tests

TESTS = "creative_tests"
TEST_ADS_MAX = 20
AUDIT_KEPT = 50
SYSTEM_ACTORS = ("", "system", "policy", "write_log", "lineage", "brain", "sweep")
PUBLIC_LABEL = ("Public signal: what a public library showed about an ad (its copy and the dates it was seen). "
                "Never performance, and never part of this test's result.")
PRIVATE_LABEL = ("Private research copied into this test by the person who saved it. It was not published and "
                 "is not part of the test's result.")
RESULT_BASIS = "The test's own ads, on this account's own results. Public signals are context, never the result."
IMMUTABLE = ("id", "client_slug", "name", "hypothesis", "brief", "sources", "lineage_id", "origin", "snapshot",
             "created_by", "created_at", "approved_by", "fingerprint")
_PUBLIC_KEEP = ("id", "native_id", "provider", "brand", "name", "copy", "hook", "headline", "first", "last", "days",
                "status", "source_url", "page_id", "platform", "format", "landing_page")


def test_collection(db, client_collection, slug):
    return db.collection(client_collection).document(slug).collection(TESTS)


def list_tests(db, client_collection, slug, limit=200):
    col = test_collection(db, client_collection, slug)
    try:
        snaps = col.limit(limit).stream()
    except AttributeError:
        snaps = list(col.stream())[:limit]
    return [s.to_dict() or {} for s in snaps]


def _clip(value, n):
    return str(value if value is not None else "")[:n]


def public_signal(row, *, via="creative intelligence"):
    """A source seen in a public library, kept as what it is: observed copy
    and dates, labelled. Metrics are never carried (a competitor has none
    here), and the observed days are named days_observed, never a result."""
    row = row if isinstance(row, dict) else {}
    kept = {k: row.get(k) for k in _PUBLIC_KEEP if row.get(k) not in (None, "", [])}
    out = {"kind": "public_signal", "via": _clip(via, 60), "label": PUBLIC_LABEL,
           "ref": _clip(kept.pop("id", "") or row.get("ref") or "", 200)}
    days = kept.pop("days", None)
    if isinstance(days, (int, float)) and not isinstance(days, bool):
        out["days_observed"] = int(days)
    status = kept.pop("status", None)
    if status:
        out["status_observed"] = _clip(status, 20)
    for k, v in kept.items():
        out[k] = _clip(v, 600) if isinstance(v, str) else v
    evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
    if evidence.get("generation"):
        out["collected"] = _clip(evidence.get("generation"), 80)
    out["snapshot_sha"] = hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()
    return out


def owned_source(row):
    """This client's own ad as the idea's source. Its performance is never
    copied into the test: owned results are read live when a test ad is
    measured."""
    row = row if isinstance(row, dict) else {}
    return {"kind": "owned_ad", "label": "The client's own ad, as the idea's starting point.",
            "ref": _clip(row.get("id"), 200), "name": _clip(row.get("name"), 200), "copy": _clip(row.get("copy"), 600)}


def private_source(item, bucket):
    """A private saved item, as a source. A saved public link is a public
    signal; an upload or a draft is private research."""
    item = item if isinstance(item, dict) else {}
    if bucket == "saves" and item.get("kind") == "reference":
        out = public_signal({"id": item.get("id"), "name": item.get("name"), "source_url": item.get("url")},
                            via="a private saved link")
        out["notes"] = _clip(item.get("notes"), 600)
        return out
    kind = "private_upload" if bucket == "saves" else "private_draft"
    return {"kind": kind, "label": PRIVATE_LABEL, "ref": _clip(item.get("id"), 200), "name": _clip(item.get("name"), 200)}


def _person(actor):
    a = str(actor or "").strip()
    if a.lower() in SYSTEM_ACTORS:
        raise ValueError("A creative test is created only by a person.")
    return a[:200]


def test_fingerprint(record):
    """The snapshot's digest: what a retry must match and what may never
    change. The moments it was made (created_at, a snapshot's copied_at) are
    left out, so a retried request finds the test it already made."""
    body = {k: record.get(k) for k in IMMUTABLE if k not in ("fingerprint", "created_at")}
    if isinstance(body.get("snapshot"), dict):
        body["snapshot"] = {k: v for k, v in body["snapshot"].items() if k != "copied_at"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def new_test(slug, actor, *, request_id, name, hypothesis, brief=None, sources=(), lineage_id="", origin=None,
             snapshot=None, now=None):
    """A creative test, created by a person, with its immutable snapshot:
    the hypothesis, the brief (kind, id and a copy of its fields), each
    source reference (public signals labelled), the Studio lineage id when
    the test uses a library asset, and where it came from."""
    by = _person(actor)
    rid = str(request_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", rid):
        raise ValueError("Request identifier required.")
    name, hypothesis = str(name or "").strip(), str(hypothesis or "").strip()
    if not 1 <= len(name) <= 160 or not 1 <= len(hypothesis) <= 2000:
        raise ValueError("Name the test (up to 160 characters) and state its hypothesis (up to 2,000).")
    if lineage_id and not re.fullmatch(r"(image|video):[A-Za-z0-9_-]{1,64}:[A-Za-z0-9]{1,16}", str(lineage_id)):
        raise ValueError("That is not a library asset version.")
    when = (now or datetime.now(timezone.utc)).isoformat()
    tid = hashlib.sha256(f"{slug}|{by}|{rid}".encode()).hexdigest()[:32]
    record = {"id": tid, "client_slug": slug, "name": name, "hypothesis": hypothesis,
              "brief": json.loads(json.dumps(brief or {}, default=str)),
              "sources": json.loads(json.dumps(list(sources or [])[:20], default=str)),
              "lineage_id": str(lineage_id or ""), "origin": json.loads(json.dumps(origin or {}, default=str)),
              "snapshot": json.loads(json.dumps(snapshot, default=str)) if snapshot is not None else None,
              "created_by": by, "created_at": when, "approved_by": by, "state": "draft", "consuming_ads": [],
              "result_basis": RESULT_BASIS,
              "audit": [{"at": when, "by": by, "what": "created by a person; nothing was sent to an ad platform"}]}
    record["fingerprint"] = test_fingerprint(record)
    return record


def save_test(ref, record):
    """Create once. A retry returns the original; a changed retry cannot
    rewrite it."""
    doc = ref.document(record["id"])
    try:
        doc.create(record)
    except Exception as error:
        if type(error).__name__ not in ("AlreadyExists", "Conflict", "Exists"):
            raise
        old = doc.get().to_dict() or {}
        if old.get("fingerprint") != record["fingerprint"]:
            raise ValueError("This test was already saved with different content. Start a new test.") from error
        return old
    return record


def add_test_ad(test, ad, actor, now=None):
    """A test ad a person added (its live read done by the route). The
    snapshot never changes; the addition is on the audit trail."""
    by = _person(actor)
    out = json.loads(json.dumps(test, default=str))
    if test_fingerprint(out) != out.get("fingerprint"):
        raise ValueError("This test's snapshot does not match its fingerprint; nothing was added.")
    ads = list(out.get("consuming_ads") or [])
    if any(a.get("ref") == ad.get("ref") for a in ads):
        return out
    if len(ads) >= TEST_ADS_MAX:
        raise ValueError(f"A test holds at most {TEST_ADS_MAX} ads.")
    when = (now or datetime.now(timezone.utc)).isoformat()
    ads.append({"platform": ad.get("platform"), "ref": ad.get("ref"), "ad_id": ad.get("ad_id"), "added_by": by,
                "added_at": when})
    out["consuming_ads"] = ads
    out["state"] = "live"
    audit = list(out.get("audit") or [])
    audit.append({"at": when, "by": by, "what": f"added test ad {ad.get('ref')}; nothing was sent to an ad platform"})
    out["audit"] = audit[-AUDIT_KEPT:]
    return out


def render_test(test, outcome, token="", action=""):
    """A test, its snapshot and each test ad's own result."""
    esc = html.escape
    srcs = ""
    for s in test.get("sources") or []:
        seen = ""
        if s.get("kind") == "public_signal":
            seen = f" Seen {esc(str(s.get('first') or ''))} to {esc(str(s.get('last') or ''))}." if s.get("first") else ""
        srcs += (f"<li><b>{esc(str(s.get('name') or s.get('ref') or 'Source'))}</b> "
                 f"<span class='muted'>{esc(str(s.get('label') or ''))}{seen}</span></li>")
    rows = ""
    for o in outcome or []:
        rows += (f"<li><b>{esc(str(o.get('ref') or ''))}</b> {esc(str(o.get('state') or ''))}: "
                 f"{esc(str(o.get('why') or ''))}</li>")
    form = ""
    if token and action:
        form = (f"<form method='post' action='{esc(action, quote=True)}' class='card'>"
                f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
                "<label>Platform<select name='platform'><option value='meta'>Meta</option>"
                "<option value='google'>Google Ads</option></select></label>"
                "<label>Test ad (a Meta ad id, or a Google Ads ad resource name)<input name='ad' required></label>"
                "<button class='btn' type='submit'>Add the test ad</button></form>")
    return (f"<article class='card ws-brief'><div class='eyebrow'>Creative test</div><h2>{esc(str(test.get('name') or ''))}</h2>"
            f"<h3>Hypothesis</h3><p>{esc(str(test.get('hypothesis') or ''))}</p>"
            f"<h3>Where the idea came from</h3><ul>{srcs or '<li>No source reference.</li>'}</ul>"
            f"<h3>Result</h3><p class='muted'>{esc(RESULT_BASIS)}</p><ul>{rows or '<li>No test ad yet.</li>'}</ul>"
            f"<p class='muted'>Created by {esc(str(test.get('created_by') or ''))} at {esc(str(test.get('created_at') or ''))}."
            " Nothing here was sent to an ad platform.</p></article>" + form)
