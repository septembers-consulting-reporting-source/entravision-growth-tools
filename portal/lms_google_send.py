"""Round 614 (decisions Oct 28 2026, item 7c, third part; LMS mission): the one
write of a search estimate push, and the read back right after it.

This is the only file of the search estimate that writes to Google Ads. It is
kept apart from the screen (lms_host.py, which never names Google Ads or a
write) and from the read only module (lms_google.py, whose reads can never
change an account), so a review can see every write in one place.

* `writer(host)` returns send(customer_id, operations, validate_only=False):
  ONE googleAds:mutate request holding every operation, with partialFailure
  off, so Google creates everything or nothing. validate_only asks Google to
  check the request and create nothing. It is never retried: a write whose
  answer was lost may have landed, so the caller records it as unknown and a
  person checks the account before anything else is sent (push.resend_findings).
* `readback_reader(host)` returns read(customer_id, result, returned): Google
  Ads Query Language searches of exactly the resources Google answered, every
  field each create set, converted to the operations' snake case names for
  push.readback_findings.

The answer is one of four plain states, never a raw Google error and never a
credential: done (with the resource names, one per operation in send order),
validated (validate only, nothing created), rejected (Google refused the whole
request, so nothing was created; Google's own words kept, at most three) and
unknown (a timeout, a server error, a cut or odd answer: it may have landed).

When the Entravision tool leaves, this file leaves with it; an Entravision
host plugs its own writer and reader into lms_send.
"""
import re
import unicodedata

try:
    import lms_google as _G
except ImportError:  # pragma: no cover - imported as portal.lms_google_send
    from portal import lms_google as _G

MUTATE = "googleAds:mutate"
SEND_TIMEOUT = (5, 120)    # connect, read: one request may hold thousands of operations
READ_TIMEOUT = (5, 20)
NAMES_PER_QUERY = 100      # resource names in one search's IN list
MAX_MESSAGES = 3
MAX_MESSAGE = 300

KINDS = ("campaign_budget", "campaign", "campaign_criterion", "ad_group", "ad_group_criterion",
         "shared_set", "shared_criterion", "campaign_shared_set", "ad_group_ad")
_RN = re.compile(r"customers/(\d{10})/[A-Za-z]+/[0-9~]+")
_FIELD = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")

# Review R614-1: "rejected" unlocks the account for a new try, so it needs both
# a status that means Google refused the request and Google's own error body
# with a refusal status. Anything else (499, a proxy's 4xx, no body) is unknown.
REFUSED_CODES = {400, 401, 403, 404, 409, 429}
REFUSED_STATUSES = {"INVALID_ARGUMENT", "UNAUTHENTICATED", "PERMISSION_DENIED", "NOT_FOUND", "ABORTED",
                    "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION"}

NOT_SENT_AUTH = "the Google Ads sign in could not be read, so nothing was sent"
NOT_SENT_REACH = "Google Ads could not be reached, so nothing was sent"
UNKNOWN = ("Google Ads did not give a clear answer, so the send may have gone through. Check the account in Google Ads "
           "before anything else is sent")


def camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(w[:1].upper() + w[1:] for w in rest)


def snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m.group(1).lower(), name)


def keys_to(obj, fn):
    """Dict keys renamed by fn at every depth; values (resource names, texts,
    enums) are never touched."""
    if isinstance(obj, dict):
        return {fn(k): keys_to(v, fn) for k, v in obj.items()}
    if isinstance(obj, list):
        return [keys_to(v, fn) for v in obj]
    return obj


def mutate_body(operations, validate_only=False) -> dict:
    """The REST request: every operation in send order, camel case keys (the
    JSON names), partial failure off, resource names only in the answer."""
    return {"mutateOperations": [keys_to(op, camel) for op in operations],
            "partialFailure": False, "validateOnly": bool(validate_only),
            "responseContentType": "RESOURCE_NAME_ONLY"}


def _digits(v) -> str:
    d = re.sub(r"[\s-]", "", str(v or ""))
    if not re.fullmatch(r"[0-9]{10}", d):
        raise ValueError("bad account id")
    return d


def _plain(text) -> str:
    """Google's words as one plain line: control and hidden characters
    (Unicode Cc and Cf, bidi marks included) dropped, at most MAX_MESSAGE."""
    t = "".join(ch for ch in str(text or "") if unicodedata.category(ch) not in ("Cc", "Cf") or ch in "\t\n")
    t = re.sub(r"\s+", " ", t).strip().replace(chr(0x2014), ",").replace(chr(0x2013), ",")
    return t[:MAX_MESSAGE]


def google_messages(body) -> list:
    """Google's own words for a refused request: each error's message, at most
    MAX_MESSAGES, plain text only (never a header, a token or a raw body)."""
    out = []
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        for d in err.get("details") or []:
            for e in (d.get("errors") or []) if isinstance(d, dict) else []:
                if isinstance(e, dict) and e.get("message"):
                    m = _plain(e["message"])
                    if m and m not in out:
                        out.append(m)
        if not out and err.get("message"):
            out.append(_plain(err["message"]))
    return out[:MAX_MESSAGES]


def answer_names(body, operations):
    """The resource names Google answered, one per operation in send order, or
    None when the answer is cut or odd (which the caller records as unknown).
    Review R614-6: each answer row must be the result of its own operation's
    kind (campaignResult for a campaign operation and so on)."""
    ops = list(operations)
    rows = body.get("mutateOperationResponses") if isinstance(body, dict) else None
    if not isinstance(rows, list) or len(rows) != len(ops):
        return None
    names = []
    for op, row in zip(ops, rows):
        want = camel(_kind_body(op)[0]) + "Result"
        if not isinstance(row, dict) or list(row) != [want] or not isinstance(row[want], dict):
            return None
        rn = row[want].get("resourceName")
        if not isinstance(rn, str) or not _RN.fullmatch(rn):
            return None
        names.append(rn)
    return names


def refused(code, body) -> bool:
    err = body.get("error") if isinstance(body, dict) else None
    return code in REFUSED_CODES and isinstance(err, dict) and err.get("status") in REFUSED_STATUSES


def writer(host, timeout=SEND_TIMEOUT, post=None):
    """send(customer_id, operations, validate_only=False) -> {state, names, messages}."""
    def send(customer_id, operations, validate_only=False):
        import requests
        cid = _digits(customer_id)
        ops = list(operations)
        try:
            mcc, access, dev = _G._auth(host)  # noqa: SLF001 - the read module's one sign in
        except Exception:  # noqa: BLE001 - nothing was sent
            return {"state": "rejected", "names": [], "messages": [NOT_SENT_AUTH]}
        do_post = post or requests.post
        body_out = mutate_body(ops, validate_only)   # review R614-2: built before anything is sent
        try:
            r = do_post(f"{_G.BASE}{cid}/{MUTATE}",
                        headers={"Authorization": f"Bearer {access}", "developer-token": dev,
                                 "login-customer-id": mcc, "Content-Type": "application/json"},
                        json=body_out, timeout=timeout, allow_redirects=False)
        except requests.exceptions.ConnectTimeout:
            return {"state": "rejected", "names": [], "messages": [NOT_SENT_REACH]}   # never connected
        except Exception:  # noqa: BLE001 - it may have landed: never retried
            return {"state": "unknown", "names": [], "messages": [UNKNOWN]}
        code = getattr(r, "status_code", 0)
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = None
        if code == 200:
            if validate_only:
                return {"state": "validated", "names": [], "messages": []}
            names = answer_names(body, ops)
            if names is None or any(_RN.fullmatch(n).group(1) != cid for n in names):
                return {"state": "unknown", "names": [], "messages": [UNKNOWN]}
            return {"state": "done", "names": names, "messages": []}
        if code == 401:
            _G.forget_auth()
        if refused(code, body):
            # Partial failure is off: a refusal means nothing at all was created.
            return {"state": "rejected", "names": [],
                    "messages": google_messages(body) or [f"Google Ads refused the request (status {code}), so nothing was created"]}
        return {"state": "unknown", "names": [], "messages": [UNKNOWN]}
    return send


# ------------------------------------------------------------------ read back

def _kind_body(op):
    (kind, body), = op.items()
    return kind.replace("_operation", ""), body.get("create", {})


def field_paths(body, prefix=""):
    """Every field a create set, as Google Ads Query Language field paths: a
    message is followed down, a list is selected whole, an empty message (such
    as Maximize clicks with no ceiling) and resource_name are left out."""
    out = []
    for k, v in body.items():
        if k == "resource_name":
            continue
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out += field_paths(v, path)
        else:
            out.append(path)
    return out


def readback_queries(result, returned):
    """[(kind, query)] for exactly the resources Google answered, each with
    every field its creates set. Raises on a name or field that is not plain."""
    by_kind, fields = {}, {}
    for op, rn in zip(result.get("operations", []), returned):
        kind, body = _kind_body(op)
        if kind not in KINDS or not isinstance(rn, str) or not _RN.fullmatch(rn):
            raise ValueError("odd resource")
        by_kind.setdefault(kind, []).append(rn)
        for p in field_paths(body):
            if not _FIELD.fullmatch(p):
                raise ValueError("odd field")
            fields.setdefault(kind, []).append(p)
    out = []
    for kind in KINDS:
        names = by_kind.get(kind)
        if not names:
            continue
        sel = [f"{kind}.resource_name"] + [f"{kind}.{p}" for p in dict.fromkeys(fields.get(kind, []))]
        for i in range(0, len(names), NAMES_PER_QUERY):
            quoted = ", ".join(f"'{n}'" for n in names[i:i + NAMES_PER_QUERY])
            out.append((kind, f"SELECT {', '.join(sel)} FROM {kind} WHERE {kind}.resource_name IN ({quoted})"))
    return out


def readback_reader(host, timeout=READ_TIMEOUT):
    """read(customer_id, result, returned) -> {resource name: fields in snake
    case}. Searches only. Raises when a search fails; the caller then passes
    None to push.readback_findings, which blocks."""
    def read(customer_id, result, returned):
        cid = _digits(customer_id)
        out = {}
        for kind, query in readback_queries(result, returned):
            for row in _G._search(host, query, timeout, cid):  # noqa: SLF001 - every page, a cut answer raises
                res = keys_to((row or {}).get(camel(kind)) or {}, snake)
                rn = res.get("resource_name")
                if isinstance(rn, str):
                    out[rn] = res
        return out
    return read
