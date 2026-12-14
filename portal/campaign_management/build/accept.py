"""Round 841 (campaign management survey, round 9 part 2a; the owner's decisions of Nov 15, D1, D2 and Q1):
the entry, `accept_build_document`. Drafting only: it checks, compiles, asks Google to validate when the
host offers that, keeps a build set (build_sets.py) and returns. It never sends. No route calls it yet;
the review page and the host's validate port are part 2b.

    accept_build_document(host, document, *, actor, idempotency_key, now=None) -> result (survey 4.5)

What it checks, in this order, each a finding in the estimator's shape (`level`, `code`, `message`,
`where`), so the estimator's screen can show them unchanged:
1. The document itself (document.check: schema, limits, a field the schema does not know).
2. The client named by `account.client_slug` exists for the host and its record is that client's
   (`client_unknown`).
3. The client opted in to changes: its `write_enabled` is set (`client_not_opted_in`). Reporting access
   never grants changes (src/write/guards.py, guard 1).
4. The account is the client's own Google Ads account (decision D1, `account_not_client`).
5. The host's write fence lets this account be changed (`host.write_refusal`, `write_refused`, with the
   host's reason). It is asked only when steps 2 to 4 pass.
Steps 2 to 5 are about the client, which can change (it opts in, its account is added, the fence lifts),
so a client refusal is answered and never kept: the answer is "refused" with its checks, no drafts and
an empty `review_url`, and nothing is written, so the same key drafts once the client is fixed (review
R841-S2, S3). A document blocked by its own check, or refused by Google, is kept as a "refused" build
set: the same document under the same key gets the same answer. Otherwise the
document is compiled (compile.compile_document) into one campaign draft, `d1`, and, when the host offers
`validate_operations(client, customer_id, operations)`, Google is asked to validate it: the port returns
findings in the same shape (a block refuses the build; a finding with any other level than warn counts
as a block) and raises on a temporary failure, which reaches the caller and keeps nothing (build_sets
rule R840-T8). An answer that is not a list of findings raises too and keeps nothing (review R841-T1,
S1): a broken port is never read as Google's yes. Without the port the draft says Google has not checked
it yet.

What later rounds must do (review R841-T6, S4, S8): a stored "drafted" build is a draft, not a permission.
Round 10's send runs guard 1, D1 and the write fence again at send time and never trusts `state` or
`validated`. The route that calls this entry (part 2b) checks that the signed in person may change the
client the document names; when its address names a client too, the two must be the same. The page
escapes every stored field.

The idempotency key is build_sets': the same key and document return the stored build set and run
nothing again (no client read inside make, no compile, no validate); the same key with another document
is refused. Input errors (a bad key or actor, a document that is not plain data, names no client or is
too large) raise build_sets.BuildSetError and keep nothing.

The host object offers: `db()`, `client(slug)` (the flat client record or None), `write_refusal(client,
platform, account)` and, optionally, `validate_operations`. The entry calls nothing else on it, so a host
that also knows how to send is never asked to. Pure, standard library only; it imports nothing from
lms_estimate or the host.
"""
import json
from decimal import Decimal

from . import build_sets as _sets
from . import compile as _compile
from . import document as _document

PLATFORM = "gads"


TRUTHY = frozenset({"true", "yes", "y", "1"})   # src/write/guards.py guard 1's own set (review R841-T2, S6)


def _truthy(v):
    return str(v or "").strip().lower() in TRUTHY


def _digits(v):
    return "".join(c for c in str(v or "") if c.isdigit())


def _plain(v, most):
    return "".join(c for c in str(v or "") if c not in _sets.HIDDEN_CHARS)[:most]


def finding(code, message, where="account", level="block"):
    return {"level": level, "code": code, "message": _plain(message, _sets.MESSAGE_MAX) or code,
            "where": _plain(where, _sets.WHERE_MAX)}


def google_said(answer):
    """The validate port's answer, which must be a list of finding dicts (review R841-T1, S1)."""
    if not isinstance(answer, list) or not all(isinstance(f, dict) for f in answer):
        raise _sets.BuildSetError("google_answer_unreadable", "Google's check could not be read, so nothing was "
                                                              "stored. Try again in a moment.")
    return _shaped(answer)


def _shaped(findings):
    """Findings in the stored shape: known levels, short codes, plain text; blocks first, at most
    CHECKS_MAX."""
    out = []
    for f in findings:
        code = str(f.get("code") or "")
        if not _sets.CODE_RE.fullmatch(code):
            code = "google_refused"
        level = "warn" if f.get("level") == "warn" else "block"
        out.append(finding(code, f.get("message"), f.get("where") or "", level))
    out.sort(key=lambda f: f["level"] != "block")
    return out[:_sets.CHECKS_MAX]


def client_checks(client, slug, customer_id, host):
    """The client findings (steps 2 to 5 in the module text)."""
    if not isinstance(client, dict) or client.get("client_slug") not in (None, slug):   # review R841-T4, S5
        return [finding("client_unknown", f"There is no client {slug} here, so nothing can be built for it.")]
    out = []
    if not _truthy(client.get("write_enabled")):
        out.append(finding("client_not_opted_in", "Changes are off for this client, so a build cannot be drafted. "
                                                  "Reporting access does not turn changes on."))
    own = _digits(client.get("gads_customer_id"))
    if not own:
        out.append(finding("account_not_client", "This client has no Google Ads account on its record, so no "
                                                 "account can be used."))
    elif _digits(customer_id) != own:
        out.append(finding("account_not_client", "This account is not the client's Google Ads account."))
    if not out:   # review R841-T3: the fence is asked only when the client and account pass
        why = host.write_refusal(client, PLATFORM, own)
        if why:
            out.append(finding("write_refused", str(why)))
    return out


def _count(doc):
    camps = doc["campaigns"]
    groups = [g for c in camps for g in c["ad_groups"]]
    return {
        "campaigns": len(camps),
        "ad_groups": len(groups),
        "keywords": sum(len(g["keywords"]) for g in groups),
        "ads": sum(len(g["ads"]) for g in groups),
        "negatives": sum(len(c["negatives"]["keywords"]) for c in camps),
        "shared_lists": sum(len(c["negatives"]["shared_lists"]) for c in camps),
    }


def _money(micros):
    return f"{(Decimal(micros) / Decimal(1_000_000)).quantize(Decimal('0.01')):,}"


def _lines(doc):
    out = []
    for c in doc["campaigns"]:
        n = len(c["ad_groups"])
        out.append(_plain(f"Campaign {c['name']}, paused, {_money(c['budget']['daily_micros'])} per day, "
                          f"{n} ad group{'' if n == 1 else 's'}", _sets.TEXT_MAX))
    return out[:_sets.PREVIEW_LINES_MAX]


def _summary(counts):
    c = counts["campaigns"]
    return (f"Search build, paused: {c} campaign{'' if c == 1 else 's'}, {counts['ad_groups']} ad groups, "
            f"{counts['keywords']} keywords, {counts['ads']} ads")


def _maker(host, client):
    def make(doc):
        checks = _shaped(_document.check(doc))
        preview = {"lines": [], "counts": {}, "tagged_urls": []}
        if any(f["level"] == "block" for f in checks):
            return {"state": "refused", "drafts": [], "checks": checks, "preview": preview}
        compiled = _compile.compile_document(doc)
        ops = compiled["operations"]
        counts = _count(doc)
        preview = {"lines": _lines(doc), "counts": dict(counts, operations=len(ops)), "tagged_urls": []}
        draft = {"draft_id": "d1", "kind": "campaign", "summary": _plain(_summary(counts), _sets.TEXT_MAX),
                 "operations": len(ops), "depends_on": [], "validated": False}
        validate = getattr(host, "validate_operations", None)
        if callable(validate):
            said = google_said(validate(client, compiled["customer_id"], ops))   # raises on a temporary failure
            checks = _shaped(checks + said)
            if any(f["level"] == "block" for f in checks):
                return {"state": "refused", "drafts": [], "checks": checks, "preview": preview}
            draft["validated"] = True
        else:
            draft["why_not"] = "Google has not been asked to check this build yet"
        return {"state": "drafted", "drafts": [draft], "checks": checks, "preview": preview}
    return make


def accept_build_document(host, document, *, actor, idempotency_key, now=None):
    """The entry (see the module text). Returns the survey 4.5 answer; never sends."""
    text = _sets.canonical(document)                 # raises BuildSetError when it is not plain data
    named = _sets._account_of(json.loads(text)).get("client_slug")   # noqa: SLF001
    if named is None:
        raise _sets.BuildSetError("doc_no_client", "The build document does not name its client, so nothing was stored.")
    slug = _sets.checked_slug(named)
    _sets.checked_key(idempotency_key)
    _sets.checked_actor(actor)
    client = host.client(slug)
    acct = _sets._account_of(json.loads(text))   # noqa: SLF001
    refused = _shaped(client_checks(client, slug, acct.get("customer_id"), host))
    if refused:   # about the client, which can change: answered, never kept
        cid = acct.get("customer_id")
        return {"build_id": _sets.build_id(slug, idempotency_key), "state": "refused",
                "account": {"client_slug": slug,
                            "customer_id": cid if isinstance(cid, str) and _sets.CUSTOMER_RE.fullmatch(cid) else "",
                            "name": ""},
                "drafts": [], "checks": refused, "preview": {"lines": [], "counts": {}, "tagged_urls": []},
                "review_url": ""}
    rec, _created = _sets.open_build(host.db(), slug, idempotency_key, document, actor, _maker(host, client), now)
    return _sets.entry_result(rec, _plain(client.get("client_name"), _sets.TEXT_MAX))
