"""Round 846 (campaign management survey, round 9, the host's side part 2; decisions Nov 15 D1, D2):
the validate only port campaign_management.build.accept asks for.

    validate(client, customer_id, operations, *, headers, version, post) -> findings

ONE googleAds:mutate request holding every operation the compile made, with validateOnly true and
partialFailure off: Google checks the whole build and creates nothing. The body is built here and
validateOnly is fixed to true before anything is sent; no argument can turn it off, and this module
has no send. HostServices.validate_operations (cm_host.py) wires it to the app's own Google sign in
for the client (google_headers) and the app's API version.

The answer, in the entry's terms (accept.google_said):
* 200 with a JSON object: Google found nothing, so the answer is [] (no findings).
* 400 INVALID_ARGUMENT with Google's own errors, every one of a kind that is about the build's own
  content (DOCUMENT_KINDS, an allow list: criterion, keyword, ad, budget, campaign, policy, text and
  size rules and the like): Google refused the build itself. Each error is one block finding: code
  `google_<the error's kind>_<its value>` in lower case, Google's message as plain text, and where in
  the build it is (operation n and the field path). The same document gets the same answer, so the
  entry keeps it as a refused build set.
  Review R846-T1, S1: a 400 is not always about the document. When any error is of an access kind
  (header, authentication, authorization, access denied, allowlist, customer, account link) the check
  raises NO_ACCESS; when any error depends on what is already in the account (a name already used,
  an account limit: ACCOUNT_STATE_KINDS and ACCOUNT_STATE_VALUES) it raises ACCOUNT_STATE with the
  findings on the exception; any other kind raises UNCLEAR. None of those is kept, so once the access
  or the account is fixed the same key can try again (build_sets rule R840-T8).
* Anything else raises ValidateError with fixed plain text, never a token, a header or a raw body:
  no sign in, Google not reached, a timeout, 401, 403, 409, 429, a server error, a redirect, a 200
  that is not a JSON object, a 400 with no readable errors. Those are about the moment or about our
  access, not about the document, so the entry keeps nothing and the same key can try again.

Before anything is sent: the account must be ten digits and the client's own Google Ads account
(D1, checked again here although the entry checks it first), and every operation must be one of the
compile's allowed kinds (a ValueError with fixed text otherwise; nothing is sent or kept). More than
Google's 10,000 operations in one request is a block finding (the document decides it). Never retried.
No exception raised here carries the original one as its cause or context (review R846-S note 3), so
an error reporter that walks the chain never meets a header.
"""
import re
import unicodedata

try:
    from campaign_management.build import compile as _compile
except ImportError:  # pragma: no cover - imported as portal.cm_validate
    from portal.campaign_management.build import compile as _compile

MUTATE = "googleAds:mutate"
TIMEOUT = (5, 120)         # connect, read; the LMS writer's, a check of thousands of changes (review R846-T note 3)
OPERATIONS_MAX = 10_000    # Google's limit for one mutate request
FINDINGS_MAX = 20
MESSAGE_MAX = 300
WHERE_MAX = 200
_VERSION = re.compile(r"v[0-9]{2}")
_CODE_PART = re.compile(r"[A-Z][A-Z0-9_]{0,40}")

NO_SIGN_IN = "The Google Ads sign in for this client could not be read, so Google was not asked to check the build."
NOT_REACHED = "Google Ads could not be reached to check the build. Try again in a moment."
UNCLEAR = "Google Ads did not give a clear answer to the check, so nothing was stored. Try again in a moment."
NO_ACCESS = "Google Ads did not let this sign in check the build for this account."
BUSY = "Google Ads is busy right now, so the build was not checked. Try again in a moment."
ACCOUNT_STATE = ("Google Ads says the account does not allow this build right now (a name already used or an "
                 "account limit), so nothing was stored. Fix it in the account, then try again.")

# Review R846-T1, S1: the error kinds about the build's own content. Anything else is not stored.
DOCUMENT_KINDS = frozenset({
    "adError", "adGroupAdError", "adGroupCriterionError", "adGroupError", "adGroupBidModifierError",
    "adSharingError", "assetError", "biddingError", "biddingStrategyError", "campaignBudgetError",
    "campaignCriterionError", "campaignError", "campaignSharedSetError", "collectionSizeError",
    "countryCodeError", "criterionError", "dateError", "dateRangeError", "distinctError", "enumError",
    "fieldError", "fieldMaskError", "functionError", "idError", "languageCodeError", "listOperationError",
    "multiplierError", "newResourceCreationError", "notEmptyError", "nullError", "operatorError",
    "policyFindingError", "policyValidationParameterError", "policyViolationError", "rangeError", "regexError",
    "settingError", "sharedCriterionError", "sharedSetError", "sizeLimitError", "stringFormatError",
    "stringLengthError", "urlFieldError",
})
ACCESS_KINDS = frozenset({
    "headerError", "authenticationError", "authorizationError", "operationAccessDeniedError",
    "notAllowlistedError", "customerError", "accountLinkError", "customerClientLinkError",
    "managerLinkError", "customerManagerLinkError",
})
ACCOUNT_STATE_KINDS = frozenset({"resourceCountLimitExceededError"})
ACCOUNT_STATE_VALUES = frozenset({"DUPLICATE_CAMPAIGN_NAME", "DUPLICATE_NAME", "DUPLICATE_SHARED_SET_NAME",
                                  "CAMPAIGN_BUDGET_NAME_ALREADY_EXISTS"})
_KIND = re.compile(r"[a-z][a-zA-Z0-9]{0,60}Error")


class ValidateError(Exception):
    """A check that did not happen or cannot be kept. The message is fixed plain text; `findings` holds
    Google's words for an ACCOUNT_STATE answer (plain, the same shape as a refusal), else []."""

    def __init__(self, message, findings=None):
        super().__init__(message)
        self.findings = list(findings or [])


def camel(name):
    head, *rest = name.split("_")
    return head + "".join(w[:1].upper() + w[1:] for w in rest)


def keys_to_camel(obj):
    """Dict keys in camel case (the JSON names) at every depth; values are never touched."""
    if isinstance(obj, dict):
        return {camel(k): keys_to_camel(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [keys_to_camel(v) for v in obj]
    return obj


def _digits(v):
    return re.sub(r"[\s-]", "", str(v or ""))


def plain(text, most=MESSAGE_MAX):
    """Google's words as one plain line: control and format characters (Cc, Cf, direction marks
    included) dropped, dashes as commas, at most `most` characters."""
    t = "".join(ch for ch in str(text or "") if unicodedata.category(ch) not in ("Cc", "Cf"))
    t = re.sub(r"\s+", " ", t).strip().replace(chr(0x2014), ",").replace(chr(0x2013), ",")
    return t[:most]


def body(operations):
    """The request: every operation in order, camel case keys, validateOnly true, partial failure
    off. Raises ValueError on an operation the compile may not make."""
    ops = list(operations)
    if not ops:
        raise ValueError("there are no operations to check")
    for op in ops:
        if not isinstance(op, dict) or len(op) != 1 or next(iter(op)) not in _compile.ALLOWED_OPERATIONS:
            raise ValueError("an operation is not one the build may send")
    out = {"mutateOperations": [keys_to_camel(op) for op in ops], "partialFailure": False,
           "validateOnly": True, "responseContentType": "RESOURCE_NAME_ONLY"}
    assert out["validateOnly"] is True   # noqa: S101 - never sent otherwise
    return out


def _where(err):
    loc = err.get("location") if isinstance(err, dict) else None
    parts = []
    for el in (loc.get("fieldPathElements") if isinstance(loc, dict) else None) or []:
        if not isinstance(el, dict):
            continue
        name = el.get("fieldName")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,60}", name):
            continue
        idx = el.get("index")
        if name in ("mutate_operations", "mutateOperations", "operations") and isinstance(idx, int) and idx >= 0:
            parts.append(f"operation {idx + 1}")
        elif isinstance(idx, int) and idx >= 0:
            parts.append(f"{name}[{idx}]")
        else:
            parts.append(name)
    return plain(", ".join(parts[:1]) + (": " + ".".join(parts[1:]) if len(parts) > 1 else ""), WHERE_MAX)


def kind_value(err):
    """(kind, value) of one Google error, e.g. ("criterionError", "KEYWORD_HAS_INVALID_CHARS"), or
    (None, None) when it is not exactly one well formed pair."""
    ec = err.get("errorCode") if isinstance(err, dict) else None
    if isinstance(ec, dict) and len(ec) == 1:
        (kind, value), = ec.items()
        if isinstance(kind, str) and _KIND.fullmatch(kind) and isinstance(value, str) and _CODE_PART.fullmatch(value):
            return kind, value
    return None, None


def _code(kind, value):
    """google_<kind>_<value>, lower case, within the build set's 64 characters (review R846-T note 2)."""
    stem = re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m.group(1).lower(), kind[:-len("Error")])
    return ("google_" + stem.lower() + "_" + value.lower())[:64].rstrip("_")


def _errors(answer):
    err = answer.get("error") if isinstance(answer, dict) else None
    if not isinstance(err, dict) or err.get("status") != "INVALID_ARGUMENT":
        return None
    out = []
    for d in err.get("details") or []:
        for e in (d.get("errors") or []) if isinstance(d, dict) else []:
            if isinstance(e, dict):
                out.append(e)
    return out


def findings(answer):
    """Google's refusal of the build itself as block findings. Raises ValidateError when an error is
    about our access (NO_ACCESS), about what is already in the account (ACCOUNT_STATE) or of a kind
    not on the document list (UNCLEAR), and when nothing can be read (UNCLEAR)."""
    errors = _errors(answer)
    if not errors:
        raise ValidateError(UNCLEAR)
    pairs = [kind_value(e) for e in errors]
    if any(k in ACCESS_KINDS for k, _v in pairs):
        raise ValidateError(NO_ACCESS)
    if any(k is None or (k not in DOCUMENT_KINDS and k not in ACCOUNT_STATE_KINDS) for k, _v in pairs):
        raise ValidateError(UNCLEAR)
    out = []
    for e, (kind, value) in zip(errors, pairs):
        msg = plain(e.get("message")) or value.replace("_", " ").lower()
        if len(out) < FINDINGS_MAX:
            out.append({"level": "block", "code": _code(kind, value), "message": msg, "where": _where(e) or "account"})
    if any(k in ACCOUNT_STATE_KINDS or v in ACCOUNT_STATE_VALUES for k, v in pairs):
        raise ValidateError(ACCOUNT_STATE, out)
    return out


def validate(client, customer_id, operations, *, headers, version, post, timeout=TIMEOUT):
    """Google's check of the build (see the module text). `headers(client)` gives the Google Ads
    request headers; `post` is requests.post or a fake with its signature."""
    cid = _digits(customer_id)
    if not re.fullmatch(r"[0-9]{10}", cid):
        raise ValidateError("The account is not a Google Ads account number, so the build was not checked.")
    if cid != _digits((client or {}).get("gads_customer_id")):
        raise ValidateError("The account is not the client's Google Ads account, so the build was not checked.")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValidateError(UNCLEAR)
    ops = list(operations)
    if len(ops) > OPERATIONS_MAX:
        return [{"level": "block", "code": "google_too_many_operations", "where": "build",
                 "message": f"The build has {len(ops):,} changes and Google checks at most {OPERATIONS_MAX:,} at once."}]
    request = body(ops)   # built before anything is sent; raises on an operation the build may not make
    sent_headers = r = None
    try:
        sent_headers = headers(client)
    except Exception:  # noqa: BLE001 - nothing was sent; the reason is never repeated
        sent_headers = None
    if not isinstance(sent_headers, dict) or not sent_headers.get("Authorization"):
        raise ValidateError(NO_SIGN_IN)   # raised outside the except: no chained exception (R846-S note 3)
    try:
        r = post(f"https://googleads.googleapis.com/{version}/customers/{cid}/{MUTATE}",
                 headers=sent_headers, json=request, timeout=timeout, allow_redirects=False)
    except Exception:  # noqa: BLE001 - a validate creates nothing, so this is only "not checked"
        r = None
    sent_headers = None   # the bearer is not kept in this frame past the request
    if r is None:
        raise ValidateError(NOT_REACHED)
    code = getattr(r, "status_code", 0)
    try:
        answer = r.json()
    except Exception:  # noqa: BLE001
        answer = None
    if code == 200:
        if not isinstance(answer, dict) or answer.get("partialFailureError"):
            raise ValidateError(UNCLEAR)
        return []
    if code == 400:
        return findings(answer)
    if code in (401, 403):
        raise ValidateError(NO_ACCESS)
    if code == 429:
        raise ValidateError(BUSY)
    raise ValidateError(UNCLEAR)
