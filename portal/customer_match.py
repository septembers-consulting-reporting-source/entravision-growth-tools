"""Customer Match from the CRM, over the Google Data Manager API.

Round 37 (Jefe: "For my people i should be able to directly choose to use
people in my crm and choose to make that a customer list for Google Ads
if i choose").

Everything here follows the Data Manager customer match guides, read in
full: the overview, create-audience, upload-data, check-results and
remove-all-members pages, plus the formatting concepts page.

  host      https://datamanager.googleapis.com/v1
  create    POST /accountTypes/{type}/accounts/{id}/userLists
  ingest    POST /audienceMembers:ingest
  status    GET  /requestStatus:retrieve?requestId=...
  removeAll POST /audienceMembers:removeAll
  scope     https://www.googleapis.com/auth/datamanager

## What this module refuses to do

**It never sends a person who declined.** The CRM records consent per
lead. `consent is False` is an exclusion with a named reason, and it is
counted in the preview so the number of people actually sent is never a
surprise.

**It never sends plaintext.** Email, phone and name are normalised then
SHA-256 hashed, hex encoded, exactly as the formatting page specifies.
The plaintext never enters a log, an audit record, a response or an
error message. Only counts and reasons travel back.

**It never claims a match.** Google returns a request id, not a result.
Processing takes up to 24 hours. Nothing here reports a list size, a
match rate or a success until `requestStatus:retrieve` says so, and a
request that is still PROCESSING says PROCESSING.

**It never guesses a country.** A local phone number with no country
code is not sent. Guessing +1 onto a number would silently build a list
of wrong people.

## The normalisation rules, verbatim from the formatting page

* email: lowercase; trim leading, trailing AND intermediate whitespace;
  for gmail.com and googlemail.com only, remove every dot before the @
  and remove the + and everything after it. For other domains the dots
  and the plus are kept, because they are part of a different address.
* phone: E.164, a leading + then digits only.
* given_name / family_name: lowercase, trim, hash.
* region_code: ISO-3166-1 alpha-2, NOT hashed.
* postal_code: trimmed, NOT hashed.

A hashed identifier is hex encoded (`Encoding: HEX`), which the page
notes is case insensitive.
"""
import json
import hashlib
import re

HOST = "https://datamanager.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/datamanager"
PRODUCT = "GOOGLE_ADS"
MAX_MEMBERS_PER_REQUEST = 10000     # "Maximum 10,000 members per request"
MAX_IDENTIFIERS_PER_MEMBER = 10     # "At most 10 userIdentifiers"
MIN_MEMBERS_FOR_TARGETING = 100     # "An audience must have at least 100 members"
DEFAULT_MEMBERSHIP_DAYS = 540       # UserList.membership_life_span: 0-540 inclusive
MAX_MEMBERSHIP_DAYS = 540

# Round 104 (Jefe): "people in my crm labeled as purchasers should
# automatically be able to be imported into google ads audience ... select
# the list that i actually want it to go to that way i can keep updating
# the necessary lists." Google learns what a list MEANS from a
# UserListCustomerType row; PURCHASERS is what the new customer acquisition
# goal reads as "existing customers". The categories offered are the ones
# a CRM can honestly assert; conflicting pairs (PURCHASERS with
# CONVERTED_LEADS on one list) are refused by Google, so one per list.
CUSTOMER_TYPES = (
    ("", "No label"),
    ("PURCHASERS", "Purchasers (existing customers for acquisition goals)"),
    ("CONVERTED_LEADS", "Converted leads"),
    ("QUALIFIED_LEADS", "Qualified leads"),
    ("DISENGAGED_CUSTOMERS", "Disengaged customers"),
    ("HIGH_VALUE_CUSTOMERS", "High value customers"),
)
CUSTOMER_TYPE_KEYS = {k for k, _ in CUSTOMER_TYPES if k}


def customer_type_operation(user_list_rn, category) -> dict:
    """One userListCustomerTypes:mutate create, Google Ads API."""
    if category not in CUSTOMER_TYPE_KEYS:
        raise CustomerMatchError(f"Unknown customer type {category!r}.")
    # Live 2026-09-18: the field is customer_type_category (proto field 3
    # of UserListCustomerType), not customer_type. Google refused the first
    # label with "Unknown name customerType".
    return {"create": {"userList": str(user_list_rn),
                       "customerTypeCategory": category}}


def sendable_lists(lists) -> list:
    """Existing lists a CRM upload may go INTO: Customer Match (CRM based)
    lists owned by this account. A shared list is read only here and a
    rule based list takes no members."""
    out = []
    for l in lists or []:
        if str(l.get("type") or "") != "CRM_BASED" or l.get("readOnly"):
            continue
        out.append(l)
    return out

GMAIL_DOMAINS = ("gmail.com", "googlemail.com")
EMAIL_RE = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+")
E164_RE = re.compile(r"\+[1-9][0-9]{7,14}")
NAME_PREFIXES = ("mr", "mrs", "ms", "miss", "dr", "prof", "sir", "rev")
NAME_SUFFIXES = ("jr", "sr", "ii", "iii", "iv", "md", "phd", "esq")


class CustomerMatchError(RuntimeError):
    """A named refusal. Never carries a plaintext identifier."""


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_email(raw) -> str:
    """The formatting page's email rule, or '' if this is not an email."""
    value = re.sub(r"\s+", "", str(raw or "")).lower()
    if not value or len(value) > 254 or not EMAIL_RE.fullmatch(value):
        return ""
    local, _, domain = value.rpartition("@")
    if domain in GMAIL_DOMAINS:
        local = local.split("+", 1)[0].replace(".", "")
        if not local:
            return ""
    return f"{local}@{domain}"


def normalize_phone(raw) -> str:
    """E.164 or nothing. A local number is never given a country."""
    value = re.sub(r"[\s().\-]", "", str(raw or "").strip())
    return value if E164_RE.fullmatch(value) else ""


def normalize_name(raw, *, suffix=False) -> str:
    value = re.sub(r"[^a-z\s'-]", "", str(raw or "").strip().lower()).strip()
    parts = [p for p in re.split(r"\s+", value) if p]
    drop = NAME_SUFFIXES if suffix else NAME_PREFIXES
    if suffix:
        while parts and parts[-1].strip(".") in drop:
            parts.pop()
    else:
        while parts and parts[0].strip(".") in drop:
            parts.pop(0)
    return " ".join(parts)


def normalize_region(raw) -> str:
    value = str(raw or "").strip().upper()
    return value if re.fullmatch(r"[A-Z]{2}", value) else ""


def normalize_postal(raw) -> str:
    value = re.sub(r"\s+", "", str(raw or "").strip())
    return value if re.fullmatch(r"[A-Za-z0-9-]{3,10}", value) else ""


def identifiers_for(lead: dict) -> list:
    """Every hashed identifier this record can supply, Data Manager shaped.

    Email and phone are separate identifiers. An address is one
    identifier and needs given name, family name, region code AND postal
    code together; a partial address is not sent, because a half address
    matches the wrong households rather than nobody."""
    out = []
    email = normalize_email(lead.get("email"))
    if email:
        out.append({"emailAddress": _sha256_hex(email)})
    phone = normalize_phone(lead.get("phone"))
    if phone:
        out.append({"phoneNumber": _sha256_hex(phone)})
    given = normalize_name(lead.get("first_name"))
    family = normalize_name(lead.get("last_name"), suffix=True)
    region = normalize_region(lead.get("country_code") or lead.get("country"))
    postal = normalize_postal(lead.get("postal_code") or lead.get("zip"))
    if given and family and region and postal:
        out.append({"address": {
            "givenName": _sha256_hex(given),
            "familyName": _sha256_hex(family),
            "regionCode": region,          # not hashed
            "postalCode": postal}})        # not hashed
    return out[:MAX_IDENTIFIERS_PER_MEMBER]


def plan_members(leads, *, require_consent=True) -> dict:
    """Turn CRM records into audience members, and account for every one
    that did not make it.

    Returns members plus a reason count. The counts are the product of
    this function; nothing downstream may report a number this did not
    produce."""
    members, reasons, seen = [], {}, set()

    def refuse(reason):
        reasons[reason] = reasons.get(reason, 0) + 1

    for lead in leads or []:
        if not isinstance(lead, dict):
            refuse("unreadable_record")
            continue
        # Consent first. The CRM stores False for a person who declined
        # the site's consent tool; None means the record did not come
        # from the tag at all and carries no consent signal.
        consent = lead.get("consent")
        if consent is False:
            refuse("declined_consent")
            continue
        if require_consent and consent is not True:
            refuse("no_recorded_consent")
            continue
        ids = identifiers_for(lead)
        if not ids:
            refuse("no_usable_identifier")
            continue
        key = tuple(sorted(str(sorted(i.items())) for i in ids))
        if key in seen:
            refuse("duplicate_person")
            continue
        seen.add(key)
        members.append({"userData": {"userIdentifiers": ids}})
    return {"members": members, "reasons": reasons,
            "eligible": len(members), "considered": len(leads or [])}


def chunks(members, size=MAX_MEMBERS_PER_REQUEST):
    for i in range(0, len(members), size):
        yield members[i:i + size]


def destination(operating_account_id, audience_id, login_account_id="") -> dict:
    """One Destination. `productDestinationId` is the Google Ads user list
    id; `operatingAccount` is the account the list lives in."""
    out = {"operatingAccount": {"accountType": PRODUCT,
                                "accountId": str(operating_account_id)},
           "productDestinationId": str(audience_id)}
    if login_account_id:
        out["loginAccount"] = {"accountType": PRODUCT,
                               "accountId": str(login_account_id)}
    return out


def create_body(display_name, description, membership_days) -> dict:
    """The userLists:create body for a contact-info Customer Match list.

    membershipDuration is seconds and Google requires exact multiples of
    24 hours, so days are the only unit this accepts."""
    days = int(membership_days)
    if not 0 < days <= MAX_MEMBERSHIP_DAYS:
        raise CustomerMatchError(
            f"Membership duration must be 1 to {MAX_MEMBERSHIP_DAYS} days.")
    name = str(display_name or "").strip()
    if not name:
        raise CustomerMatchError("Name the list.")
    return {"displayName": name,
            "description": str(description or "").strip() or name,
            "membershipDuration": f"{days * 86400}s",
            "ingestedUserListInfo": {
                "contactIdInfo": {"dataSourceType": "DATA_SOURCE_TYPE_FIRST_PARTY"},
                "uploadKeyTypes": ["CONTACT_ID"]}}


def ingest_body(members, dest, *, validate_only=True) -> dict:
    """The audienceMembers:ingest body.

    `termsOfService.customerMatchTermsOfServiceStatus` must be ACCEPTED
    or Google refuses the upload; that is a statement that the operating
    account has accepted Google's Customer Match terms, and the caller
    passes it because the caller is the one who knows.

    Consent is sent GRANTED at the request level because `plan_members`
    has already excluded everyone whose record does not carry consent.
    The two facts must stay joined: loosen the filter and this claim
    stops being true."""
    if not members:
        raise CustomerMatchError("There are no eligible members to send.")
    if len(members) > MAX_MEMBERS_PER_REQUEST:
        raise CustomerMatchError(
            f"At most {MAX_MEMBERS_PER_REQUEST:,} members in one request.")
    return {"destinations": [dest], "audienceMembers": list(members),
            "consent": {"adUserData": "CONSENT_GRANTED",
                        "adPersonalization": "CONSENT_GRANTED"},
            "encoding": "HEX",
            "termsOfService": {"customerMatchTermsOfServiceStatus": "ACCEPTED"},
            "validateOnly": bool(validate_only)}


def remove_all_body(dest, *, remove_as_of=None, validate_only=True) -> dict:
    """audienceMembers:removeAll. This empties the list; it does not
    delete the list, which is a separate userLists operation."""
    out = {"destinations": [dest], "validateOnly": bool(validate_only)}
    if remove_as_of:
        out["removeAsOfTime"] = str(remove_as_of)
    return out


def remove_body(members, dest, *, validate_only=True) -> dict:
    """audienceMembers:remove (round 567): the same members shape and
    encoding as ingest_body, for people deleted on the People tab. Google
    takes no consent or terms on a removal. Hashes only, as ingest."""
    if not members:
        raise CustomerMatchError("There are no members to remove.")
    if len(members) > MAX_MEMBERS_PER_REQUEST:
        raise CustomerMatchError(
            f"At most {MAX_MEMBERS_PER_REQUEST:,} members in one request.")
    return {"destinations": [dest], "audienceMembers": list(members),
            "encoding": "HEX", "validateOnly": bool(validate_only)}


# ------------------------------------------------------------- responses

TERMINAL = ("SUCCESS", "FAILED", "FAILURE", "PARTIAL_SUCCESS")


def read_status(body) -> dict:
    """What requestStatus:retrieve actually said.

    The REST reference spells failure FAILED and the diagnostics guide
    spells it FAILURE. Both are treated as terminal failure; neither is
    rewritten into the other, and an unrecognised status is reported as
    itself rather than mapped onto a guess."""
    rows = ((body or {}).get("requestStatusPerDestination") or [])
    out = []
    for row in rows:
        status = str(row.get("requestStatus") or "") or "UNREPORTED"
        errors = []
        for entry in ((row.get("errorInfo") or {}).get("errorCounts") or []):
            errors.append({"reason": str(entry.get("reason") or "UNSPECIFIED"),
                           "records": entry.get("recordCount")})
        out.append({
            "destination": ((row.get("destination") or {})
                            .get("productDestinationId") or ""),
            "status": status,
            "terminal": status in TERMINAL,
            "errors": errors})
    if not out:
        return {"state": "unavailable", "rows": [],
                "detail": "Google returned no per destination status, so this "
                          "request's outcome is unknown. It is not a failure "
                          "and it is not a success."}
    return {"state": "complete", "rows": out,
            "detail": "Processing can take up to 24 hours; some requests "
                      "finish in about 30 minutes."}


# ------------------------------------------ list state (round 137, L31)
#
# One send can be several requests; Google answers each on its own. The
# send's delivery state is all of them together: accepted only when every
# request succeeded, failed when any failed, partial when any partly did,
# processing while any has no final answer, unknown when Google gave no per
# destination answer. Accepted is not ready: a list is ready only when Google
# also shows it populated (members it can serve to). A failed or partial
# upload is never ready, whatever the list held before.
DELIVERY_STATES = ("sent", "processing", "accepted", "partial", "failed", "unknown")


def delivery_state(statuses) -> str:
    got = [str(x or "") for x in (statuses or [])]
    if not got:
        return "sent"
    if any(x in ("FAILED", "FAILURE") for x in got):
        return "failed"
    if any(x == "PARTIAL_SUCCESS" for x in got):
        return "partial"
    if any(x in ("", "UNREPORTED") for x in got):
        return "unknown" if all(x in ("", "UNREPORTED") for x in got) else "processing"
    if all(x == "SUCCESS" for x in got):
        return "accepted"
    return "processing"


def population_state(size, membership_status="") -> str:
    """populated, empty or unknown, from the user list's own read. A
    missing size is unknown, never empty."""
    if str(membership_status or "").upper() == "CLOSED":
        return "closed"
    if size is None or size == "":
        return "unknown"
    try:
        return "populated" if int(size) > 0 else "empty"
    except (TypeError, ValueError):
        return "unknown"


def list_readiness(record: dict) -> tuple:
    """(state, sentence) for a list record. Ready needs the latest delivery
    accepted and the list populated."""
    deliveries = (record or {}).get("deliveries") or []
    last = deliveries[-1] if deliveries else {}
    d = last.get("state") or "sent"
    pop = ((record or {}).get("population") or {}).get("state") or "unknown"
    land = last.get("land") or {}
    if land.get("state") == "FAILED":
        # Round 223 (every write must land): what failed, and the one fix.
        return "failed", (str(land.get("why") or "The latest upload failed.") + " " + str(land.get("fix") or "")).strip()
    if d == "failed":
        return "failed", "Google refused the latest upload. The list is not ready, whatever it held before."
    if d == "partial":
        return "partial", "Google took only part of the latest upload. The list is not ready until a full upload is accepted."
    if d in ("sent", "processing", "unknown"):
        return "waiting", "Google has not finished the latest upload, so the list is not ready yet."
    if pop == "populated":
        return "ready", "Accepted and populated: Google can use this list."
    if pop == "closed":
        return "closed", "Accepted, but the list is closed to new members."
    return "accepted", ("Accepted, not populated yet: Google took the upload and has not matched members it can serve "
                        "to. Matching can take up to two days.")


def definition_id(filters: dict, customer_type: str = "", days="") -> str:
    """The fixed cohort definition a list was built from (its CRM view, label
    and membership days). A later quality read compares like with like only
    under the same id."""
    body = json.dumps({"filters": {k: v for k, v in (filters or {}).items() if k != "page"},
                       "customer_type": customer_type or "", "days": str(days or "")}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


# ------------------------------------------------------------- transport

class DataManager:
    """The four Data Manager calls, over an injected authenticated caller.

    `call(method, url, json=None, params=None)` is supplied by the host
    with the datamanager scope already bound, so nothing here stores a
    token or knows how one is obtained. Every method returns what Google
    said or raises CustomerMatchError with a cause that contains no
    plaintext identifier.
    """

    def __init__(self, call):
        self._call = call

    def _json(self, method, url, **kw):
        try:
            response = self._call(method, url, **kw)
            response.raise_for_status()
            return response.json() if response.content else {}
        except CustomerMatchError:
            raise
        except Exception as exc:  # noqa: BLE001 - the cause belongs on screen
            err = CustomerMatchError(_cause(exc))
            # Round 223: Google answered and refused (a 4xx other than a
            # timeout or a rate limit), or the answer was lost and the
            # request may have been processed.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            err.answered = isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)
            err.status_code = status if isinstance(status, int) else None
            try:
                code = str(((exc.response.json() or {}).get("error") or {}).get("status") or "")
            except Exception:  # noqa: BLE001
                code = ""
            err.google_status = code if re.fullmatch(r"[A-Z_]{1,40}", code) else ""
            raise err from None

    def create_list(self, account_type, account_id, body, *, validate_only=False):
        url = (f"{HOST}/accountTypes/{account_type}/accounts/"
               f"{account_id}/userLists")
        params = {"validateOnly": "true"} if validate_only else None
        out = self._json("POST", url, json=body, params=params)
        name = str((out or {}).get("name") or "")
        return {"name": name, "id": name.rsplit("/", 1)[-1] if name else "",
                "raw": out}

    def ingest(self, body):
        out = self._json("POST", f"{HOST}/audienceMembers:ingest", json=body)
        return {"requestId": str((out or {}).get("requestId") or ""),
                "warnings": (out or {}).get("fieldWarnings") or []}

    def status(self, request_id):
        out = self._json("GET", f"{HOST}/requestStatus:retrieve",
                         params={"requestId": str(request_id)})
        return read_status(out)

    def remove_all(self, body):
        out = self._json("POST", f"{HOST}/audienceMembers:removeAll", json=body)
        return {"requestId": str((out or {}).get("requestId") or "")}

    def remove(self, body):
        """Round 567: audienceMembers:remove, for one deleted person."""
        out = self._json("POST", f"{HOST}/audienceMembers:remove", json=body)
        return {"requestId": str((out or {}).get("requestId") or "")}



# ------------------------------------------------------------------ Microsoft (round 289, dormant)
# Docket M2 slice 11, part 1: Microsoft Ads Customer Match payloads, pure
# and dormant (nothing sends them yet; part 2 adds the reviewed send).
# Microsoft's rules (read Oct 12 2026, campaign-management-service,
# bingads-13: applycustomerlistuserdata, customerlistuserdata,
# customerlistitemsubtype, customerlist, addaudiences):
#   POST .../CampaignManagement/v13/CustomerListUserData/Apply, one list and
#   at most 1,000 items per call; Email is the only item type Microsoft
#   takes (Phone and CRM are "not currently supported", 8002); each item is
#   the SHA-256 of the email as 64 lowercase hex characters (8004 for plain
#   text); AcceptCustomerMatchTerm true on every call once data is sent
#   (false is 8003), so it is sent only when a person's recorded
#   acceptance is passed in, never by default; Replace removes everything
#   on the list first, so only the first call of a full refresh replaces
#   and the rest add; a list needs 300 people before Microsoft uses it.
#   AddAudiences (POST .../Audiences): Type CustomerList, Name up to 128,
#   Scope Account with ParentId the account, MembershipDuration 1 to 390
#   days (or -1), at most 100 per call.
# UNVERIFIED: Microsoft does not say how an email is normalized before it
# is hashed. These trim it and lowercase it, and keep Gmail dots and plus
# parts (removing them is Google's rule, not Microsoft's).
MS_MAX_ITEMS = 1000
MS_MIN_PEOPLE = 300
MS_MEMBERSHIP_DAYS = (1, 390)
MS_NAME_MAX = 128
MS_ACTIONS = ("Add", "Remove", "Replace")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def ms_email_hash(raw) -> str:
    """The email trimmed and lowercased, SHA-256, lowercase hex; '' when it
    is not an email."""
    value = re.sub(r"\s+", "", str(raw or "")).lower()
    if not value or len(value) > 254 or not EMAIL_RE.fullmatch(value):
        return ""
    return _sha256_hex(value)


def ms_plan(leads, *, require_consent=True) -> dict:
    """CRM records as Microsoft list items (email hashes only), and a count
    of every one that did not make it, the way plan_members counts."""
    leads = list(leads or [])   # review R289-T1: a generator counts too
    items, reasons, seen = [], {}, set()

    def refuse(reason):
        reasons[reason] = reasons.get(reason, 0) + 1
    for lead in leads:
        if not isinstance(lead, dict):
            refuse("unreadable_record")
            continue
        consent = lead.get("consent")
        if consent is False:
            refuse("declined_consent")
            continue
        if require_consent and consent is not True:
            refuse("no_recorded_consent")
            continue
        h = ms_email_hash(lead.get("email"))
        if not h:
            refuse("no_usable_email")
            continue
        if h in seen:
            refuse("duplicate_person")
            continue
        seen.add(h)
        items.append(h)
    return {"items": items, "reasons": reasons, "eligible": len(items), "considered": len(leads),
            "enough": len(items) >= MS_MIN_PEOPLE}


def ms_apply_bodies(audience_id, items, action: str, *, terms_accepted) -> list:
    """The ApplyCustomerListUserData bodies for one list, 1,000 items each.
    A full refresh (Replace) replaces only in its first call and adds in
    the rest. `terms_accepted` must be True, a person's recorded acceptance
    of Microsoft's Customer Match terms; anything else refuses."""
    if terms_accepted is not True:
        raise CustomerMatchError("Microsoft's Customer Match terms have not been accepted for this account")
    if action not in MS_ACTIONS:
        raise CustomerMatchError("the list change must be Add, Remove or Replace")
    aid = str(audience_id or "")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", aid):
        raise CustomerMatchError("the Microsoft list id is not readable")
    items = list(items or [])
    if not items:
        raise CustomerMatchError("there is no one to send")
    if any(not isinstance(i, str) or not _HEX64.fullmatch(i) for i in items):
        raise CustomerMatchError("an item is not an email hash")
    if len(set(items)) != len(items):
        raise CustomerMatchError("an email hash is listed twice")
    out = []
    for n, start in enumerate(range(0, len(items), MS_MAX_ITEMS)):
        act = "Add" if action == "Replace" and n else action
        out.append({"CustomerListUserData": {"AcceptCustomerMatchTerm": True, "ActionType": act, "AudienceId": aid,
                                             "CustomerListItemSubType": "Email",
                                             "CustomerListItems": items[start:start + MS_MAX_ITEMS]}})
    return out


def ms_audience_body(name, account_id, membership_days, description: str = "") -> dict:
    """The AddAudiences body for one customer list in the account's own
    scope. Nothing about a person goes in it."""
    nm = str(name or "").strip()
    if not nm or len(nm) > MS_NAME_MAX:
        raise CustomerMatchError("a Microsoft list name is 1 to 128 characters")
    acct = str(account_id or "")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", acct):
        raise CustomerMatchError("the Microsoft account id is not readable")
    try:
        if isinstance(membership_days, bool):
            raise TypeError
        days = int(membership_days)
    except (TypeError, ValueError):
        raise CustomerMatchError("membership must be a whole number of days") from None
    if days != -1 and not MS_MEMBERSHIP_DAYS[0] <= days <= MS_MEMBERSHIP_DAYS[1]:
        raise CustomerMatchError("membership is 1 to 390 days, or no end")
    body = {"Type": "CustomerList", "Name": nm, "Scope": "Account", "ParentId": acct, "MembershipDuration": days}
    if description:
        if len(str(description)) > 1024:   # review R289-S3: refused, never cut
            raise CustomerMatchError("a Microsoft list description is at most 1,024 characters")
        body["Description"] = str(description)
    return {"Audiences": [body]}


# ------------------------------------------------------------------ Microsoft terms and destination (round 293)
# Docket M2 slice 11, part 2a (risk R3). STILL SENDS NOTHING to Microsoft.
#
# The terms record: an owner of the agency (round 315: or an admin or
# manager of the agency, or September staff) records, per client and per
# Microsoft account, that the agency has consent to upload hashed customer
# emails to that account and accepts Microsoft's Customer Match terms.
# Stored in MS_TERMS_COLLECTION as `<slug>:<account id>`. The record is the
# ONLY source of ms_apply_bodies' `terms_accepted` (review R289-S2): a
# caller passes `terms_accepted=ms_terms_accepted(record, account_id, slug=slug)`,
# which refuses a record for another account and one that names no person
# or no time. Policy: recording again while an acceptance stands keeps the
# first record (who and when stay the first person's); withdrawing clears
# the person and the time, so nothing can be sent until it is recorded
# again. Every accept and withdraw is kept in the record's events (the
# newest 20; round 315, review R315-S2: when the list is full, agency
# staff's oldest events go first, so an owner's and September staff's stay).
#
# Round 295 (Jefe's decision 4, review R293-S1): an agency owner OR
# September staff may record and withdraw it, and the record says which:
# accepted_source and withdrawn_source ("org" for the agency's owner,
# "system" for September staff), and each event's "source". The pages say
# "recorded by September staff" for "system". A record from before round
# 295 has no source and reads as before, with no label. ms_terms_accepted's
# rules do not change: the source is shown, never checked.
#
# Round 315 (Jefe's decision 3 of Oct 13): agency staff whose role may
# change ad accounts (the "ads" capability: admin and manager, as Manage and
# Add as negative use) may record and withdraw it too, with source "member".
# Analysts, read only roles, client sign ins and signed links still may not.
# Round 359 (Jefe's decision 4 of Oct 14, R315-S3): that includes withdrawing
# or replacing an acceptance an owner ("org") or September staff ("system")
# recorded; nothing checks who recorded the standing acceptance.
# The pages say "recorded by agency staff" for "member"; a client's own sign
# in sees "agency staff", never an email.
#
# The destination: the account's own customer lists, read on demand in a
# lazy frame (never on the page's first paint), or a new list, shown as the
# AddAudiences body ms_audience_body would build. No request is sent.

MS_TERMS_COLLECTION = "september_ms_customer_match_terms"
# Microsoft's agreements page. Help article 56920 is not referenced anywhere
# in this code base, so the agreements page is the link (round 293 brief).
MS_TERMS_URL = "https://about.ads.microsoft.com/en/resources/policies/microsoft-advertising-agreements"
MS_TERMS_EVENTS = 20
MS_FRAME = "cm-ms-lists"
MS_DEFAULT_DAYS = 30


def _digits(v) -> str:
    return "".join(ch for ch in str(v or "") if ch.isdigit())


def ms_terms_key(slug, account_id) -> str:
    acct = _digits(account_id)
    if not slug or not acct:
        raise CustomerMatchError("the Microsoft account id is not readable")
    return f"{slug}:{acct}"


def _utc_iso(now) -> str:
    import datetime as _dt
    if not isinstance(now, _dt.datetime) or now.tzinfo is None:
        raise CustomerMatchError("the time of a terms record must be a UTC time")
    return now.astimezone(_dt.timezone.utc).isoformat(timespec="seconds")


def ms_terms_accepted(record, account_id, *, slug) -> bool:
    """What ms_apply_bodies takes as `terms_accepted`, from the stored record
    and nothing else: True for an acceptance of THIS client (`slug`) and THIS
    account that names a person and a UTC time and was not withdrawn since;
    anything else raises CustomerMatchError.

    Round 297 (review R293-T3): the record's client_slug must be `slug` (a
    record with none is refused), and a withdrawn_at at or after accepted_at
    (or one that cannot be read) refuses it even if accepted_by is still set."""
    import datetime as _dt
    if not isinstance(record, dict):
        raise CustomerMatchError("Microsoft's Customer Match terms have not been accepted for this account")
    acct = _digits(account_id)
    if not acct or _digits(record.get("account_id")) != acct:
        raise CustomerMatchError("the recorded acceptance is for another Microsoft account")
    held_slug = str(record.get("client_slug") or "").strip()
    if not held_slug:
        raise CustomerMatchError("the recorded acceptance names no client")
    if not slug or held_slug != str(slug):
        raise CustomerMatchError("the recorded acceptance is for another client")
    who = str(record.get("accepted_by") or "").strip().lower()
    if not who or not EMAIL_RE.fullmatch(who):
        raise CustomerMatchError("the recorded acceptance names no person")
    try:
        at = _dt.datetime.fromisoformat(str(record.get("accepted_at") or ""))
    except ValueError:
        at = None
    if at is None or at.tzinfo is None or at.utcoffset() != _dt.timedelta(0):
        raise CustomerMatchError("the recorded acceptance has no time")
    gone = str(record.get("withdrawn_at") or "").strip()
    if gone:
        try:
            off = _dt.datetime.fromisoformat(gone)
        except ValueError:
            off = None
        if off is None or off.tzinfo is None or off >= at:
            raise CustomerMatchError("the recorded acceptance was withdrawn")
    return True


def ms_terms_state(record, account_id, *, slug) -> dict:
    """The record as the pages show it; never raises."""
    rec = record if isinstance(record, dict) else {}
    try:
        ok = ms_terms_accepted(rec, account_id, slug=slug)
        why = ""
    except CustomerMatchError as exc:
        ok, why = False, str(exc)
    events = [{"action": str(ev.get("action") or ""), "by": str(ev.get("by") or ""), "at": str(ev.get("at") or ""),
               "source": _ms_source(ev.get("source"))}
              for ev in rec.get("events") or [] if isinstance(ev, dict)][-MS_TERMS_EVENTS:]
    return {"accepted": ok, "why": why, "by": str(rec.get("accepted_by") or "") if ok else "",
            "at": str(rec.get("accepted_at") or "") if ok else "",
            "source": _ms_source(rec.get("accepted_source")) if ok else "",
            "withdrawn_by": str(rec.get("withdrawn_by") or ""), "withdrawn_at": str(rec.get("withdrawn_at") or ""),
            "withdrawn_source": _ms_source(rec.get("withdrawn_source")), "events": events}


MS_TERMS_SOURCES = ("org", "system", "member")
# Round 315 (review R315-S1): the viewers who see the recording person's
# email, kept apart from the sources a record may hold.
MS_EMAIL_VIEWERS = ("org", "system")
MS_STAFF_WORDS = "recorded by September staff"
MS_MEMBER_WORDS = "recorded by agency staff"
# Round 315: who may record the terms, as the pages say it.
MS_RECORDERS = "an owner, admin or manager of the agency"
MS_RECORDERS_START = MS_RECORDERS[0].upper() + MS_RECORDERS[1:]
MS_CLIENT_CANNOT = "Only your agency can record or withdraw this."
# Round 359 (Jefe's decision 4 of Oct 14): agency staff may withdraw or
# replace an acceptance whoever recorded it, an owner's and September
# staff's included; the history keeps every change.
MS_REPLACE_WORDS = (f"{MS_RECORDERS_START} can withdraw or replace this acceptance, whoever recorded it. To "
                    "replace it, withdraw it and record it again under your own email. The history shows both.")


def _ms_source(v) -> str:
    """"org", "system", "member" (round 315), or "" (unknown: a record
    from before round 295)."""
    v = str(v or "").strip().lower()
    return v if v in MS_TERMS_SOURCES else ""


def ms_source_words(source) -> str:
    """Round 315: ", recorded by September staff" or ", recorded by agency
    staff" for those sources; "" for an owner and for an old record."""
    src = _ms_source(source)
    return {"system": f", {MS_STAFF_WORDS}", "member": f", {MS_MEMBER_WORDS}"}.get(src, "")


def ms_terms_who(by, at, source="") -> str:
    """Round 295: "x@y at T UTC", plus ", recorded by September staff" when
    September staff recorded it (round 315: or ", recorded by agency staff").
    Plain text; the caller escapes it."""
    return f"{by} at {at} UTC" + ms_source_words(source)


MS_AGENCY_WORDS = "an owner of the agency"
MS_STAFF_NAME = "September staff"
MS_MEMBER_NAME = "agency staff"


def ms_terms_for_viewer(terms, viewer_source) -> dict:
    """Round 297 (review R293-S3): the terms state as a viewer may see it.
    Agency side ("org" or "system") sees the emails; anyone else (a client's
    own sign in) sees "an owner of the agency", or "September staff" where
    staff recorded it (round 315: "agency staff" where agency staff did), in
    place of every email."""
    if str(viewer_source or "") in MS_EMAIL_VIEWERS:
        return terms
    out = dict(terms or {})

    def name(by, src):
        if not by:
            return by, src
        return {"system": MS_STAFF_NAME, "member": MS_MEMBER_NAME}.get(_ms_source(src), MS_AGENCY_WORDS), ""
    out["by"], out["source"] = name(out.get("by"), out.get("source"))
    out["withdrawn_by"], out["withdrawn_source"] = name(out.get("withdrawn_by"), out.get("withdrawn_source"))
    out["events"] = [dict(ev, **dict(zip(("by", "source"), name(ev.get("by"), ev.get("source")))))
                     for ev in out.get("events") or []]
    return out


def _events(held, action, who, at, source="") -> list:
    old = [e for e in (held or {}).get("events") or [] if isinstance(e, dict)]
    new = {"action": action, "by": who, "at": at}
    if _ms_source(source):
        new["source"] = _ms_source(source)
    out = old + [new]
    # Round 315 (review R315-S2): agency staff ("member") may now withdraw
    # and record again; their oldest events make room first, so repeated
    # cycles never push an owner's or September staff's events out.
    # Round 359 (Jefe's decision 4 of Oct 14, R315-S3; review of round 359):
    # agency staff may replace an owner's or September staff's acceptance
    # (withdraw it, then record it again). Making room never leaves two
    # acceptances side by side, so the history never reads as one acceptance
    # after another with the change between them gone: a staff withdrawal
    # followed by a staff acceptance goes with it as a pair, and a staff
    # event whose going would join two acceptances is passed over. With no
    # staff event to drop, the oldest event goes (dropping the first event
    # never joins two). The newest event is never dropped; every pass drops
    # at least one event, so the loop ends.
    while len(out) > MS_TERMS_EVENTS:
        del out[_ms_drop_span(out)]
    return out


def _ms_accepted(ev) -> bool:
    return isinstance(ev, dict) and ev.get("action") == "accepted"


def _ms_drop_span(out) -> slice:
    """Round 359: the events to drop to make room (see _events)."""
    last = len(out) - 1
    for i, ev in enumerate(out[:last]):
        if _ms_source(ev.get("source")) != "member":
            continue
        nxt = out[i + 1]
        if ev.get("action") == "withdrawn" and i + 1 < last and _ms_accepted(nxt) \
                and _ms_source(nxt.get("source")) == "member":
            return slice(i, i + 2)
        if not (i > 0 and _ms_accepted(out[i - 1]) and _ms_accepted(nxt)):
            return slice(i, i + 1)
    return slice(0, 1)


def ms_terms_accept(held, *, slug, account_id, email, now, source="") -> tuple:
    """(body to store, notice). body is None when an acceptance of this
    account already stands: the first record is kept. Round 295: `source`
    is where the person's role came from ("org" or "system"; round 315:
    "member" for agency staff)."""
    acct = _digits(account_id)
    ms_terms_key(slug, acct)
    who = str(email or "").strip().lower()
    if not EMAIL_RE.fullmatch(who):
        raise CustomerMatchError("an acceptance needs the signed in person's email")
    at = _utc_iso(now)
    state = ms_terms_state(held, acct, slug=slug)
    if state["accepted"]:
        return None, (f"Already recorded by {state['by']} at {state['at']} UTC. The first record is kept; "
                      "withdraw it to record it again.")
    src = _ms_source(source)
    body = {"client_slug": slug, "account_id": acct, "accepted_by": who, "accepted_at": at,
            "accepted_source": src, "terms_url": MS_TERMS_URL, "withdrawn_by": "", "withdrawn_at": "",
            "withdrawn_source": "", "events": _events(held, "accepted", who, at, src)}
    return body, f"Recorded: {who} accepted Microsoft's Customer Match terms for account {acct} at {at} UTC."


def ms_terms_withdraw(held, *, slug, account_id, email, now, source="") -> tuple:
    """(body to store, notice). body is None when there is nothing to
    withdraw. The person and the time are cleared, so ms_terms_accepted
    refuses the record from then on."""
    acct = _digits(account_id)
    who = str(email or "").strip().lower()
    at = _utc_iso(now)
    if not ms_terms_state(held, acct, slug=slug)["accepted"]:
        return None, "There is no acceptance on record for this account, so there is nothing to withdraw."
    src = _ms_source(source)
    body = dict(held, accepted_by="", accepted_at="", accepted_source="", withdrawn_by=who, withdrawn_at=at,
                withdrawn_source=src, events=_events(held, "withdrawn", who, at, src))
    return body, f"Withdrawn by {who} at {at} UTC. Nothing can be sent to this account's lists until it is recorded again."


def _ms_esc(v) -> str:
    from html import escape
    return escape(str(v if v is not None else ""), quote=True)


MS_DAYS_WORDS = f"membership is {MS_MEMBERSHIP_DAYS[0]} to {MS_MEMBERSHIP_DAYS[1]} days"


def ms_create_preview(name, account_id, days) -> dict:
    """What a new list would be: ms_audience_body's body, or the refusal in
    plain words. Nothing is sent."""
    # Round 297 (review R293-T1): the portal offers 1 to 390 days only, so
    # no end (-1) and anything else outside the range is refused here with
    # the form's own words; ms_audience_body itself still takes -1.
    try:
        body = ms_audience_body(name, account_id, days)["Audiences"][0]
    except CustomerMatchError as exc:
        msg = str(exc)
        return {"body": None, "error": MS_DAYS_WORDS if msg.startswith("membership is") else msg}
    if not MS_MEMBERSHIP_DAYS[0] <= body["MembershipDuration"] <= MS_MEMBERSHIP_DAYS[1]:
        return {"body": None, "error": MS_DAYS_WORDS}
    return {"body": body, "error": ""}


def ms_render_section(*, account_id, leads, terms, terms_href, frame_src, page_action, keep_args,
                      list_name, days, send_href="", csrf="", can_send=False, block="", runs=None,
                      made=None) -> str:
    """The Customer Match page's Microsoft section. Reads nothing from
    Microsoft: the lists come later in a lazy frame (frame_src). Round 294:
    with send_href, the list choice sits in a form that asks for a review
    (never a send), and a new list goes through its own review."""
    e = _ms_esc
    plan = ms_plan(leads or [])
    eligible, considered = plan["eligible"], plan["considered"]
    words = {"declined_consent": "declined the site's consent tool", "no_recorded_consent": "carry no recorded consent",
             "no_usable_email": "have no usable email", "duplicate_person": "are the same person as someone already counted",
             "unreadable_record": "could not be read"}
    rows = "".join(f"<li><b>{n:,}</b> {e(words.get(k, k.replace('_', ' ')))}</li>"
                   for k, n in sorted(plan["reasons"].items(), key=lambda kv: -kv[1]))
    if terms.get("accepted"):
        staff = ms_source_words(terms.get("source"))
        terms_line = (f"<p>Microsoft's Customer Match terms: accepted by <b>{e(terms['by'])}</b> at "
                      f"{e(terms['at'])} UTC{staff}. <a href='{e(terms_href)}'>See or withdraw</a></p>")
    else:
        terms_line = ("<p class='crm-banner warn'>Microsoft's Customer Match terms have not been accepted for this "
                      f"account, so nothing could be sent to it. {MS_RECORDERS_START} can record it on "
                      f"<a href='{e(terms_href)}'>the terms page</a>.</p>")
    short = "" if plan["enough"] else (f" This view has {eligible:,}, so a list made from it would not be used "
                                       "yet.")
    counted = (f"<p><b>{eligible:,}</b> of {considered:,} people in this view have a usable email and recorded "
               "consent. Microsoft takes only emails, hashed." + (f" {considered - eligible:,} cannot:" if rows else "")
               + "</p>" + (f"<ul class='ready'>{rows}</ul>" if rows else "")
               + f"<p class='muted'><span class='warn'>&#9679;</span> Microsoft uses a customer list only once it "
               f"has at least {MS_MIN_PEOPLE} people.{e(short)}</p>")
    pv = ms_create_preview(list_name, account_id, days)
    if pv["body"]:
        b = pv["body"]
        span = "no end" if b["MembershipDuration"] == -1 else f"{b['MembershipDuration']} days"
        preview = (f"<p class='muted' data-ms-create-preview>A new list would be: a customer list named "
                   f"<b>{e(b['Name'])}</b>, keeping each person for {e(span)}, in account {e(b['ParentId'])}'s own "
                   "scope. No request is sent from here.</p>")
    else:
        preview = f"<p class='crm-banner bad'>{e(pv['error'][:1].upper() + pv['error'][1:])}.</p>"
    hidden = "".join(f"<input type='hidden' name='{e(k)}' value='{e(v)}'>" for k, v in keep_args)
    create = (f"<form method='get' action='{e(page_action)}' class='cm-ms-create'>{hidden}"
              "<h4>Or create a list</h4><div class='cm-grid'>"
              f"<label>List name<input name='ms_name' maxlength='{MS_NAME_MAX}' value='{e(list_name)}'></label>"
              f"<label>Membership duration (days)<input name='ms_days' type='number' min='{MS_MEMBERSHIP_DAYS[0]}' "
              f"max='{MS_MEMBERSHIP_DAYS[1]}' value='{e(days)}'><small class='muted'>{MS_MEMBERSHIP_DAYS[0]} to "
              f"{MS_MEMBERSHIP_DAYS[1]}. How long Microsoft keeps a person on the list.</small></label></div>"
              "<div class='row'><button class='btn'>Show the new list</button></div></form>" + preview)
    frame = (f"<turbo-frame id='{MS_FRAME}' src='{e(frame_src)}' loading='lazy'>"
             "<p class='muted' role='status'>Reading the account's customer lists from Microsoft.</p></turbo-frame>")
    if not send_href:
        return ("<div class='cm cm-ms'><div class='card'><h2>Microsoft Advertising customer list</h2>"
                f"<p class='muted'>Where these people would go in Microsoft Advertising account <b>{e(account_id)}</b>. "
                "Sending to Microsoft is not turned on yet: this section reads the account's lists and shows what "
                "would be sent, and sends nothing.</p>" + terms_line + counted
                + "<h3>Destination</h3>" + frame + create + "</div></div>")
    made_note = ""
    m = (made or {}).get("latest") if isinstance(made, dict) else None
    if isinstance(m, dict) and m.get("state") in ("unknown", "sending"):
        made_note = (f"<p class='crm-banner warn' data-ms-made>Creating the list {e(m.get('name'))} at "
                     f"{e(str(m.get('at') or '')[:16].replace('T', ' '))} UTC got no readable answer, so it may have "
                     "been made. Look at the account's lists above before creating another.</p>")
    ids = (f"<input type='hidden' name='csrf' value='{e(csrf)}'>"
           f"<input type='hidden' name='account_id' value='{e(account_id)}'>")
    if not can_send:
        why = "Only an owner of the agency can send to Microsoft or create a list."
    else:
        why = block
    acts = "".join(f"<option value='{k}'>{e(v[:1].upper() + v[1:])}</option>" for k, v in MS_ACTION_WORDS.items())
    if why:
        controls = f"<p class='crm-banner warn' data-ms-block>{e(why)}</p>"
        new_list = ""
    else:
        controls = (f"<label>Change<span class='cm-select'><select name='ms_action'>{acts}</select></span></label>"
                    "<div class='row'><button class='btn primary' name='action' value='review'>Review the send"
                    "</button></div><p class='muted'>Reviewing sends nothing. The next page shows exactly what "
                    "would go to Microsoft, and only that page sends it.</p>")
        new_list = ("" if not pv["body"] else
                    f"<form method='post' action='{e(send_href)}' class='cm-ms-new'>{ids}"
                    f"<input type='hidden' name='ms_name' value='{e(pv['body']['Name'])}'>"
                    f"<input type='hidden' name='ms_days' value='{e(pv['body']['MembershipDuration'])}'>"
                    "<div class='row'><button class='btn' name='action' value='create_review'>Review creating this "
                    "list</button></div></form>")
    return ("<div class='cm cm-ms'><div class='card'><h2>Microsoft Advertising customer list</h2>"
            f"<p class='muted'>Where these people go in Microsoft Advertising account <b>{e(account_id)}</b>. "
            "Every send and every new list is reviewed first and sent only on a person's own approval.</p>"
            + terms_line + counted + "<h3>Destination</h3>"
            + f"<form method='post' action='{e(send_href)}' class='cm-ms-send'>{ids}" + frame + controls + "</form>"
            + create + new_list + made_note + ms_runs_table(runs) + "</div></div>")


def ms_lists_frame(lists, *, note: str = "") -> str:
    """The lazy frame's answer: the account's customer lists to choose from,
    or one plain sentence."""
    e = _ms_esc
    if note:
        return f"<turbo-frame id='{MS_FRAME}'><p class='muted' role='status'>{e(note)}</p></turbo-frame>"
    if not lists:
        inner = "<p class='muted'>This account has no customer lists yet. Create one below.</p>"
    else:
        def size(v):
            return "not given" if v is None else f"{v:,}"
        opts = "".join(f"<option value='{e(l['id'])}'>{e(l['name'])} &middot; list {e(l['id'])}</option>" for l in lists)
        body = "".join(f"<tr><td>{e(l['name'])}<br><small class='muted'>list {e(l['id'])}</small></td>"
                       f"<td>{e('no end' if l.get('days') == -1 else (str(l['days']) + ' days') if l.get('days') is not None else 'not given')}</td>"
                       f"<td class='num'>{e(size(l.get('search_size')))}</td></tr>" for l in lists)
        inner = (f"<label>Choose a list<span class='cm-select'><select name='ms_list_id'>{opts}</select></span>"
                 "<small class='muted'>The account's own customer lists, read from Microsoft just now.</small></label>"
                 "<div class='tablewrap'><table class='cm-table'><thead><tr><th>List</th><th>Membership</th>"
                 f"<th>Search size</th></tr></thead><tbody>{body}</tbody></table></div>")
    return f"<turbo-frame id='{MS_FRAME}'>{inner}</turbo-frame>"


def ms_terms_page(*, name, account_id, connected, terms, owner, csrf, action, back, notice="", error="",
                  client_view=False) -> str:
    """The terms page: Microsoft's terms link, what accepting means, the
    record, and (for whoever may record it: round 315, `owner` is true for an
    owner, admin or manager of the agency and September staff) the record
    and withdraw forms."""
    e = _ms_esc
    head = (f"<div class='cm'><div class='card'><h2>Microsoft Customer Match terms</h2>"
            + (f"<p class='crm-banner bad'>{e(error)}</p>" if error else "")
            + (f"<p class='crm-banner good'>{e(notice)}</p>" if notice else ""))
    if not connected:
        return head + (f"<p class='muted'>{e(name)} has no Microsoft Advertising account connected, so there is "
                       f"nothing to accept terms for.</p><p><a href='{e(back)}'>Back to the customer list</a></p>"
                       "</div></div>")
    means = (f"<p>Microsoft's terms: <a href='{e(MS_TERMS_URL)}' target='_blank' rel='noopener noreferrer'>"
             "Microsoft Advertising agreements</a>, which include the Customer Match terms.</p>"
             f"<p>Accepting means the agency confirms it has consent to upload hashed customer emails for "
             f"Microsoft Advertising account <b>{e(account_id)}</b>, and accepts Microsoft's Customer Match terms "
             "for this account. Microsoft requires this before any customer list data is sent. It is recorded with "
             "your email and the time. Recording it sends nothing to Microsoft.</p>")
    if terms.get("accepted"):
        state = f"<p><b>Accepted</b> by {e(ms_terms_who(terms['by'], terms['at'], terms.get('source')))}.</p>"
    else:
        state = "<p><b>Not accepted.</b> Nothing can be sent to this account's customer lists.</p>"
        if terms.get("withdrawn_by"):
            state += (f"<p class='muted'>Last withdrawn by "
                      f"{e(ms_terms_who(terms['withdrawn_by'], terms['withdrawn_at'], terms.get('withdrawn_source')))}"
                      ".</p>")
    # Round 295: the record's events, newest first, each saying who and when
    # and, for September staff (round 315: or agency staff), who recorded it.
    said = {"accepted": "Accepted", "withdrawn": "Withdrawn"}
    history = "".join(f"<li>{e(said.get(ev['action'], ev['action'].capitalize()))} by "
                      f"{e(ms_terms_who(ev['by'], ev['at'], ev.get('source')))}</li>"
                      for ev in reversed(terms.get("events") or []) if ev.get("by"))
    if history:
        state += f"<h3>History</h3><ul class='muted'>{history}</ul>"
    forms = ""
    if owner and not terms.get("accepted"):
        forms = (f"<form method='post' action='{e(action)}'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                 f"<input type='hidden' name='account_id' value='{e(account_id)}'>"
                 "<label class='cm-check'><input type='checkbox' name='confirm' value='1' required><span>The agency "
                 "has consent to upload hashed customer emails for this account and accepts Microsoft's Customer "
                 "Match terms for it.</span></label>"
                 "<div class='row'><button class='btn primary' name='action' value='accept'>Record the acceptance"
                 "</button></div></form>")
    elif owner:
        forms = (f"<form method='post' action='{e(action)}'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                 f"<input type='hidden' name='account_id' value='{e(account_id)}'>"
                 "<p class='muted'>Withdrawing removes the acceptance, so nothing can be sent to this account's "
                 f"customer lists until it is recorded again. {MS_REPLACE_WORDS}</p>"
                 "<div class='row'><button class='btn' name='action' value='withdraw'>Withdraw the acceptance"
                 "</button></div></form>")
    else:
        # Round 315 (review R315-S6): a client's own sign in reads "your agency".
        forms = (f"<p class='muted'>{MS_CLIENT_CANNOT}</p>" if client_view
                 else f"<p class='muted'>Only {MS_RECORDERS} can record or withdraw this.</p>")
    return head + means + state + forms + f"<p><a href='{e(back)}'>Back to the customer list</a></p></div></div>"


# ------------------------------------------------------------------ Microsoft send (round 294)
# Docket M2 slice 11, part 2b (risk R3): the reviewed send to a Microsoft
# customer list. Pure parts only; the routes live in app.py.
#
# A send is two steps, like Google's: a person reviews it (the list, the
# change, how many people, how many calls) and then approves exactly what
# they reviewed. The approval is a key over the client, the Microsoft
# account, the list, the change and the hashed people themselves, so a
# change in the CRM view, the list, the account or the action between the
# two steps makes the approval stale and nothing is sent.
#
# Each ApplyCustomerListUserData call's answer is recorded (review
# R289-S1). A run that stops after its first call is "partly refreshed: N
# of M sent", never done, and the next send of that list finishes it: a
# full refresh whose first call (the Replace) was confirmed is finished as
# Add for everyone (adding a hash again changes nothing). Only the error
# names and codes Microsoft gives are kept, never its free text.
#
# AddAudiences runs only on a person's own approval, in the account's own
# scope, one list per click. An answer that cannot be read is held: the
# page says to look at the account's lists before creating another.

MS_APPLY_PATH = "/CustomerListUserData/Apply"
MS_ADD_PATH = "/Audiences"
MS_RUNS_COLLECTION = "september_ms_customer_match_runs"
MS_MADE_COLLECTION = "september_ms_customer_lists_made"
MS_RUN_STALE_MINUTES = 15
MS_RUN_HISTORY = 20
MS_KEY_VERSION = "mscm1"
MS_SIZE_NOTE = ("Microsoft reports a list's size about 48 hours after a send. The sizes in the list table are "
                "Microsoft's own, read when the page opens; nothing here reports a match before Microsoft does.")
MS_ACTION_WORDS = {"Add": "add these people to the list",
                   "Replace": "replace the list with exactly these people (a full refresh)",
                   "Remove": "remove these people from the list"}


def ms_scope_refusal(several, scoped, *, none=False) -> str:
    """Review R293-S2: why a client's customer lists are not sent to, or "".
    A list belongs to the whole account, so a client that reads several
    Microsoft accounts, or only some campaigns of one, is refused. Round 297
    (review R293-T4): `none` (zero Microsoft account views) says so plainly."""
    if none:
        return "No Microsoft account is read for this client, so nothing is sent to its customer lists."
    if several:
        return "This client reads more than one Microsoft account, so nothing is sent to its customer lists."
    if scoped:
        return ("This client reads only some campaigns of its Microsoft account. Customer lists belong to the "
                "whole account, so nothing is sent to them from here.")
    return ""


def ms_list_id(raw) -> str:
    """A Microsoft list id as digits, or '' when it is not one."""
    v = str(raw or "").strip()
    return v if re.fullmatch(r"[1-9][0-9]{0,19}", v) else ""


def ms_run_key(slug, account_id) -> str:
    return ms_terms_key(slug, account_id)


def ms_people(items) -> str:
    """One digest of the people in a send (their hashes, in order)."""
    return hashlib.sha256("\n".join(items or []).encode()).hexdigest()


def ms_list_run(held, list_id, now=None) -> dict:
    """The list's last run as the pages judge it: a run still "sending"
    after MS_RUN_STALE_MINUTES is unfinished, so it reads as "partly"
    (review R294-T6): it may have partly landed."""
    import datetime as _dt
    run = ((held or {}).get("lists") or {}).get(str(list_id)) if isinstance(held, dict) else None
    if not isinstance(run, dict):
        return {}
    if run.get("status") == "sending":
        try:
            at = _dt.datetime.fromisoformat(str(run.get("at") or ""))
        except ValueError:
            at = None
        now = now or _dt.datetime.now(_dt.timezone.utc)
        if at is None or at.tzinfo is None or now - at >= _dt.timedelta(minutes=MS_RUN_STALE_MINUTES):
            return dict(run, status="partly", stale=True)
    return run


def _whole(v) -> int:
    try:
        return max(0, int(v)) if not isinstance(v, bool) else 0
    except (TypeError, ValueError):
        return 0


def ms_plan_send(held, list_id, action, items, now=None) -> dict:
    """What a send does, given the list's last run: {"action", "start"}.
    A part done run of the SAME people and the same change resumes from its
    first call that was not confirmed (the spec's "retries the remaining
    batches"); a full refresh whose Replace call was confirmed is finished
    as Add. Different people, or another change, start over: a full refresh
    of a changed view is a full Replace again (review R294-T2)."""
    if action not in MS_ACTIONS:
        raise CustomerMatchError("the list change must be Add, Remove or Replace")
    run = ms_list_run(held, list_id, now)
    if run.get("status") != "partly" or run.get("people") != ms_people(items) or run.get("chosen", run.get("action")) != action:
        return {"action": action, "start": 0}
    start = _whole(run.get("start")) + _whole(run.get("batches_sent"))
    total = -(-len(items) // MS_MAX_ITEMS)
    if start <= 0 or start >= total:
        return {"action": action, "start": 0}
    return {"action": "Add" if action == "Replace" else action, "start": start}


def ms_approval_key(slug, account_id, list_id, action, items, start=0) -> str:
    """What a person approves: the client, the account, the list, the change,
    where it starts and the people (as their hashes, in order). Any change
    makes it stale."""
    acct, lid = _digits(account_id), ms_list_id(list_id)
    if not slug or not acct or not lid or action not in MS_ACTIONS:
        raise CustomerMatchError("the send is not fully described, so it cannot be approved")
    raw = json.dumps([MS_KEY_VERSION, slug, acct, lid, action, int(start), len(items or []), ms_people(items)],
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


_CODE = re.compile(r"[A-Za-z0-9_]{1,80}")


def ms_code_name(name, code=None) -> str:
    """A Microsoft error name kept in a record: letters, digits and _ only
    (review R294-S6), else the numeric code, else "refused"."""
    n = str(name or "").strip()
    if _CODE.fullmatch(n):
        return n
    if isinstance(code, int) and not isinstance(code, bool):
        return str(code)
    return "refused"


def ms_error_names(errors) -> list:
    """Microsoft's error names (or numeric codes) from a BatchError list;
    never the message, which can quote a value."""
    out = []
    for e in errors or []:
        out.append(ms_code_name(e.get("ErrorCode"), e.get("Code")) if isinstance(e, dict) else "unreadable")
    return out


def ms_settle_apply(got, size):
    """One ApplyCustomerListUserData answer for a call of `size` items:
    {"ok": True} when PartialErrors is present and empty (or null) and no
    operation error is given; {"ok": False, "failed": n, "codes": [...]}
    when it names errors by item (the rest of the call landed: review
    R294-T1); None when it cannot be read (no PartialErrors, operation
    errors, an index outside the call): not confirmed, never counted."""
    if not isinstance(got, dict) or "PartialErrors" not in got:
        return None
    if got.get("OperationErrors") or got.get("Errors"):
        return None
    pe = got.get("PartialErrors")
    if pe is None or pe == []:
        return {"ok": True, "failed": 0, "codes": []}
    if not isinstance(pe, list):
        return None
    idx = set()
    for e in pe:
        i = e.get("Index") if isinstance(e, dict) else None
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < size:
            return None
        idx.add(i)
    return {"ok": False, "failed": len(idx), "codes": ms_error_names(pe)}


def ms_settle_add(got):
    """One AddAudiences answer for one list: {"id": ...} when Microsoft gave
    the new list's id and no error; {"codes": [...]} when it refused (no id,
    errors named); None when it cannot be read (it may have been made)."""
    if not isinstance(got, dict):
        return None
    if got.get("OperationErrors") or got.get("Errors"):
        return None
    ids, pe = got.get("AudienceIds"), got.get("PartialErrors")
    if pe is not None and not isinstance(pe, list):
        return None
    pe = pe or []
    if isinstance(ids, list) and len(ids) == 1 and ms_list_id(ids[0]) and not pe:
        return {"id": ms_list_id(ids[0])}
    if pe and isinstance(ids, list) and len(ids) == 1 and ids[0] is None:
        return {"codes": ms_error_names(pe)}
    return None


def ms_run(items, action, *, list_id, terms_accepted, post, record, start=0, chosen=None) -> dict:
    """Sends one list change batch by batch, from call `start`.
    post(body) -> ("answer", got); ("refused", [codes]) when Microsoft
    refused the whole call (nothing changed); ("lost", why) when the call
    may have reached Microsoft; ("not_tried", why) when it never left (out
    of time); ("withdrawn", why) when it never left because the terms record
    no longer holds (round 316, review R315-S4). record(progress) is called before every call; when it
    raises, nothing more leaves. Status: done (every call from start
    confirmed whole), refused (nothing left or the first call was refused
    whole: nothing changed), partly (anything else: N of M sent)."""
    items = list(items or [])
    bodies = ms_apply_bodies(list_id, items[start * MS_MAX_ITEMS:], action, terms_accepted=terms_accepted)
    run = {"list_id": str(list_id), "action": action, "chosen": chosen or action, "start": int(start),
           "people": ms_people(items), "items_total": len(items), "batches_total": start + len(bodies),
           "batches_sent": 0, "items_sent": min(len(items), int(start) * MS_MAX_ITEMS), "status": "sending", "calls": [], "codes": []}
    landed = False
    for n, body in enumerate(bodies, start=start):
        size = len(body["CustomerListUserData"]["CustomerListItems"])
        try:
            record(dict(run, calls=list(run["calls"])))
        except Exception as exc:  # noqa: BLE001 - not recorded first, so it does not leave
            run["calls"].append({"n": n, "state": "not_recorded", "items": size, "codes": [ms_code_name(type(exc).__name__)]})
            break
        state, got = post(body)
        if state == "answer":
            done = ms_settle_apply(got, size)
            if done is None:
                landed = True
                run["calls"].append({"n": n, "state": "unread", "items": size, "codes": []})
                break
            if not done["ok"]:
                landed = True
                run["calls"].append({"n": n, "state": "partial", "items": size, "codes": done["codes"][:20]})
                run["codes"] = done["codes"][:20]
                run["items_sent"] += size - done["failed"]
                break
            run["calls"].append({"n": n, "state": "sent", "items": size, "codes": []})
            run["batches_sent"] += 1
            run["items_sent"] += size
            landed = True
            continue
        if state == "refused":
            codes = [ms_code_name(c) for c in (got or [])][:10] or ["refused"]
            run["calls"].append({"n": n, "state": "refused", "items": size, "codes": codes})
            run["codes"] = codes
        elif state == "not_tried":
            run["calls"].append({"n": n, "state": "not_tried", "items": size, "codes": []})
        elif state == "withdrawn":
            # Round 316 (review R316-3, R316-6): why it did not leave, kept
            # with the call so the words and the history can say it.
            why = "terms_unreadable" if got == "terms_unreadable" else "terms_withdrawn"
            run["calls"].append({"n": n, "state": "withdrawn", "items": size, "codes": [why]})
            run["codes"] = [why]
        else:
            landed = True
            run["calls"].append({"n": n, "state": "lost", "items": size, "codes": []})
        break
    if run["batches_sent"] == len(bodies):
        run["status"] = "done"
    elif not landed and not start:
        run["status"] = "refused"
    else:
        run["status"] = "partly"
    return run


def ms_run_words(run) -> str:
    """One plain sentence for a finished (or unfinished) run."""
    total, sent = _whole(run.get("items_total")), _whole(run.get("items_sent"))
    lid = run.get("list_id") or ""
    if run.get("status") == "done":
        more = (" This finished an earlier send that stopped part way." if _whole(run.get("start")) else "")
        return f"Sent to Microsoft: list {lid}, every call confirmed ({total:,} people).{more} {MS_SIZE_NOTE}"
    last = (run.get("calls") or [{}])[-1]
    if run.get("status") == "refused":
        if last.get("state") == "not_recorded":
            return "Nothing was sent: the send could not be recorded first, so nothing went to Microsoft."
        if last.get("state") == "not_tried":
            return "Nothing was sent: there was not enough time left to reach Microsoft. Send again."
        if last.get("state") == "withdrawn":
            if "terms_unreadable" in (last.get("codes") or []):
                return ("Nothing was sent: the Customer Match terms record could not be read just before the call, "
                        "so it did not leave. Send again.")
            return ("Nothing was sent: Microsoft's Customer Match terms for this account were withdrawn before "
                    "the call left. Record them again on the terms page, then send again.")
        return ("Microsoft refused the send (" + ", ".join(run.get("codes") or ["no name given"])
                + "). Nothing was changed on the list.")
    if run.get("stale"):
        return (f"A send to list {lid} did not finish ({sent:,} of {total:,} confirmed) and may have partly "
                "landed. This is not done. Send again to finish it; adding a person twice changes nothing.")
    why = {"unread": "Microsoft's answer to a call could not be read, so it may have landed",
           "lost": "a call got no answer from Microsoft, so it may have landed",
           "partial": "Microsoft did not take some people in a call (" + ", ".join(run.get("codes") or []) + ")",
           "refused": "Microsoft refused a call (" + ", ".join(run.get("codes") or []) + ")",
           "not_tried": "there was not enough time for the next call, so it did not leave",
           "withdrawn": ("the Customer Match terms record could not be read, so the next call did not leave"
                         if "terms_unreadable" in (last.get("codes") or []) else
                         "Microsoft's Customer Match terms were withdrawn, so the next call did not leave. Record "
                         "them again on the terms page first"),
           "not_recorded": "the next call could not be recorded first, so it did not leave"}.get(
        last.get("state"), "the send stopped")
    return (f"Partly refreshed: {sent:,} of {total:,} confirmed sent to list {lid}; {why}. This is not done. "
            "Send again to finish it; adding a person twice changes nothing.")


def ms_runs_update(held, run, *, list_id, by, at) -> dict:
    """The per account runs record with this run stored as the list's
    latest, and a short history. No hash of a person is kept: only one
    digest of the whole send, to know whether a later send is the same
    people. No free text from Microsoft."""
    held = dict(held or {})
    lists = dict(held.get("lists") or {})
    lists[str(list_id)] = dict(run, by=by, at=at, calls=list(run.get("calls") or [])[-MS_RUN_HISTORY:])
    hist = [h for h in held.get("history") or [] if isinstance(h, dict)]
    if run.get("status") != "sending":
        hist = (hist + [{k: run.get(k) for k in ("list_id", "action", "status", "items_total", "items_sent",
                                                  "codes")} | {"by": by, "at": at}])[-MS_RUN_HISTORY:]
    held.update(lists=lists, history=hist)
    return held


def ms_claim(held, *, list_id, now) -> str:
    """Why a send to this list may not start now, or "": another send of the
    same account is running (started under MS_RUN_STALE_MINUTES ago)."""
    import datetime as _dt
    for lid, run in ((held or {}).get("lists") or {}).items():
        if not isinstance(run, dict) or run.get("status") != "sending":
            continue
        try:
            at = _dt.datetime.fromisoformat(str(run.get("at") or ""))
        except ValueError:
            at = None
        if at is not None and at.tzinfo is not None and now - at < _dt.timedelta(minutes=MS_RUN_STALE_MINUTES):
            return (f"A send to this account's list {lid} started at {at.strftime('%H:%M')} UTC and has not "
                    "finished. Nothing was sent; open the page again in a few minutes.")
    return ""


def ms_made_claim(held, now) -> str:
    """Why a new list may not be created now, or "": another creation on
    this account is running, or the last one got no readable answer, within
    MS_RUN_STALE_MINUTES (review R294-T7). After that the page still warns."""
    import datetime as _dt
    m = (held or {}).get("latest") if isinstance(held, dict) else None
    if not isinstance(m, dict) or m.get("state") not in ("sending", "unknown"):
        return ""
    try:
        at = _dt.datetime.fromisoformat(str(m.get("at") or ""))
    except ValueError:
        at = None
    if at is None or at.tzinfo is None or now - at < _dt.timedelta(minutes=MS_RUN_STALE_MINUTES):
        return ("A list was being created on this account a moment ago and its answer is not known. Nothing was "
                "created; look at the account's lists, then try again in a few minutes if it is not there.")
    return ""


def ms_made_update(held, entry) -> dict:
    held = dict(held or {})
    hist = [h for h in held.get("history") or [] if isinstance(h, dict)]
    held.update(latest=entry, history=(hist + [entry])[-MS_RUN_HISTORY:] if entry.get("state") != "sending" else hist)
    return held


def ms_review_page(*, name, account_id, list_id, list_name, action, chosen, plan, key, csrf, action_href,
                   back, block="", terms=None, last_note="", start=0) -> str:
    """The approval step: exactly what would be sent, and (when nothing
    blocks it) the form that sends that and nothing else."""
    e = _ms_esc
    batches = max(0, (-(-plan["eligible"] // MS_MAX_ITEMS) if plan["eligible"] else 0) - int(start))
    terms = terms or {}
    rows = (f"<tr><th>Microsoft account</th><td>{e(account_id)}</td></tr>"
            f"<tr><th>List</th><td>{e(list_name or 'list')} &middot; list {e(list_id)}</td></tr>"
            f"<tr><th>Change</th><td>{e(MS_ACTION_WORDS.get(action, action))}</td></tr>"
            f"<tr><th>People</th><td>{plan['eligible']:,} of {plan['considered']:,} in this view "
            f"(emails only, hashed)</td></tr>"
            f"<tr><th>Calls to Microsoft</th><td>{batches:,} (at most {MS_MAX_ITEMS:,} people "
            "each)</td></tr>")
    if terms.get("accepted"):
        rows += (f"<tr><th>Terms</th><td>accepted by "
                 f"{e(ms_terms_who(terms.get('by'), terms.get('at'), terms.get('source')))}</td></tr>")
    note = f"<p class='crm-banner warn'>{e(last_note)}</p>" if last_note else ""
    short = ("" if plan["enough"] else
             f"<p class='muted'>Microsoft uses a list only once it has at least {MS_MIN_PEOPLE} people; this view "
             f"has {plan['eligible']:,}.</p>")
    head = (f"<div class='cm'><div class='card'><h2>Review the Microsoft send</h2>"
            f"<p class='muted'>{e(name)}. Nothing has been sent. This is exactly what the send would do.</p>"
            + note + f"<div class='tablewrap'><table class='cm-table'><tbody>{rows}</tbody></table></div>" + short)
    if block:
        return head + (f"<p class='crm-banner bad'>{e(block)}</p><p><a href='{e(back)}'>Back to the customer list"
                       "</a></p></div></div>")
    if start:
        calls = "1 confirmed call" if int(start) == 1 else f"{int(start):,} confirmed calls"
        head += (f"<p class='muted'>The last send of these same people to this list stopped after "
                 f"{calls}, so this send finishes it from call {int(start) + 1:,}"
                 + (", adding the rest (the full refresh's first call already replaced the list)" if action != chosen
                    else "") + ".</p>")
    if chosen == "Remove":
        head += ("<p class='muted'>Remove takes out everyone in this view with a usable email, whatever their "
                 "consent, so people who withdrew consent can be removed.</p>")
    form = (f"<form method='post' action='{e(action_href)}'><input type='hidden' name='csrf' value='{e(csrf)}'>"
            f"<input type='hidden' name='account_id' value='{e(account_id)}'>"
            f"<input type='hidden' name='ms_list_id' value='{e(list_id)}'>"
            f"<input type='hidden' name='ms_action' value='{e(chosen)}'>"
            f"<input type='hidden' name='key' value='{e(key)}'>"
            f"<input type='hidden' name='start' value='{int(start)}'>"
            "<label class='cm-check'><input type='checkbox' name='confirm' value='1' required><span>Send exactly "
            "this to Microsoft. If the people in this view change before I send, nothing is sent.</span></label>"
            "<div class='row'><button class='btn primary' name='action' value='send'>Send to Microsoft</button>"
            f"<a class='btn' href='{e(back)}'>Back</a></div></form>")
    return head + form + "</div></div>"


def ms_create_review(*, name, account_id, body, csrf, action_href, back, block="", keep_args=()) -> str:
    """The approval step for a new list (AddAudiences)."""
    e = _ms_esc
    span = "no end" if body["MembershipDuration"] == -1 else f"{body['MembershipDuration']} days"
    head = (f"<div class='cm'><div class='card'><h2>Create a Microsoft customer list</h2>"
            f"<p class='muted'>{e(name)}. Nothing has been created yet.</p>"
            f"<p>A customer list named <b>{e(body['Name'])}</b>, keeping each person for {e(span)}, in account "
            f"{e(account_id)}'s own scope. Nobody is added to it until a separate send.</p>")
    if block:
        return head + (f"<p class='crm-banner bad'>{e(block)}</p><p><a href='{e(back)}'>Back to the customer list"
                       "</a></p></div></div>")
    return head + (f"<form method='post' action='{e(action_href)}'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                   f"<input type='hidden' name='account_id' value='{e(account_id)}'>"
                   f"<input type='hidden' name='ms_name' value='{e(body['Name'])}'>"
                   f"<input type='hidden' name='ms_days' value='{e(body['MembershipDuration'])}'>"
                   "<label class='cm-check'><input type='checkbox' name='confirm' value='1' required><span>Create this "
                   "list in the Microsoft account.</span></label>"
                   "<div class='row'><button class='btn primary' name='action' value='create'>Create the list</button>"
                   f"<a class='btn' href='{e(back)}'>Back</a></div></form></div></div>")


def ms_runs_table(held, now=None) -> str:
    """The last sends to this account's lists, newest first, and any list
    whose last send did not finish (review R294-T6)."""
    e = _ms_esc
    hist = [h for h in (held or {}).get("history") or [] if isinstance(h, dict)][::-1][:10]
    open_ = []
    for lid in sorted(((held or {}).get("lists") or {}).keys()):
        r = ms_list_run(held, lid, now)
        if r.get("stale") or r.get("status") == "partly":
            open_.append(f"<p class='crm-banner warn' data-ms-open>{e(ms_run_words(r))}</p>")
    if not hist and not open_:
        return ""
    words = {"done": "sent", "partly": "partly refreshed, not done", "refused": "refused, nothing changed"}
    body = "".join(f"<tr><td>{e(str(h.get('at') or '')[:16].replace('T', ' '))} UTC<br><small class='muted'>"
                   f"{e(h.get('by'))}</small></td><td>list {e(h.get('list_id'))}<br><small class='muted'>"
                   f"{e(h.get('action'))}</small></td><td class='num'>{_whole(h.get('items_sent')):,} of "
                   f"{_whole(h.get('items_total')):,}</td><td>{e(words.get(h.get('status'), h.get('status')))}"
                   + (f"<br><small class='muted'>{e(', '.join(str(c) for c in h.get('codes') or []))}</small>"
                      if isinstance(h.get('codes'), list) and h.get('codes') else "")
                   + "</td></tr>" for h in hist)
    table = ("" if not hist else
             "<div class='tablewrap'><table class='cm-table'><thead><tr><th>When</th><th>List</th>"
             "<th class='num'>People</th><th>State</th></tr></thead><tbody>" + body + "</tbody></table></div>")
    return "<h3>Sends to Microsoft</h3>" + "".join(open_) + table + f"<p class='muted'>{e(MS_SIZE_NOTE)}</p>"


def answered(exc) -> bool:
    """True when Google answered and refused; False when the answer was
    lost (no response, a timeout, a rate limit or a server error)."""
    return bool(getattr(exc, "answered", False))


def stored_words(exc) -> str:
    """Review R223-5: what is kept in a record or an alert about a refusal:
    the HTTP status and Google's status code only, never Google's free
    text, which can quote a field value."""
    status = getattr(exc, "status_code", None)
    code = getattr(exc, "google_status", "") or ""
    if status:
        return f"Google refused the upload (HTTP {status}{', ' + code if code else ''})."
    return "Google refused the upload."


def _cause(exc) -> str:
    """Status plus Google's own message. Never a token, never a payload:
    the payload is people."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    detail = ""
    try:
        err = (resp.json() or {}).get("error") or {}
        detail = str(err.get("message") or err.get("status") or "")[:300]
    except Exception:  # noqa: BLE001
        detail = ""
    if status == 403 and "datamanager" not in detail.lower():
        detail = (detail + " This usually means the signed in Google account "
                           "has not granted the Data Manager scope, which is "
                           "a separate consent from Google Ads.").strip()
    if status and detail:
        return f"Google returned HTTP {status}: {detail}"
    if status:
        return f"Google returned HTTP {status}."
    return f"The request did not reach Google ({type(exc).__name__})."


# ------------------------------------------------------------- the page

def render_page(*, slug, name, ctx_range, preview, lists, sends, gads_id,
                scope_ok, csrf, base_href, notice="", error="", syncs=None,
                filters_label="", maker="September", fenced=False):
    """The People page's Customer Match panel.

    Everything it states is something a caller measured: the eligible
    count and every exclusion reason come from plan_members, the lists
    come from a Google Ads read, and a send's outcome comes from
    requestStatus:retrieve. Nothing here reports a match rate, because
    nothing here has been told one."""
    from html import escape as esc
    reasons = (preview or {}).get("reasons") or {}
    eligible = int((preview or {}).get("eligible") or 0)
    considered = int((preview or {}).get("considered") or 0)
    words = {
        "declined_consent": "declined the site's consent tool",
        "no_recorded_consent": "carry no recorded consent",
        "no_usable_identifier": "have no email, no international phone number and no complete address",
        "duplicate_person": "are the same person as someone already counted",
        "unreadable_record": "could not be read",
    }
    rows = "".join(
        f"<li><b>{count:,}</b> {esc(words.get(key, key.replace('_', ' ')))}</li>"
        for key, count in sorted(reasons.items(), key=lambda kv: -kv[1]))
    short = eligible < MIN_MEMBERS_FOR_TARGETING
    head = (f"<div class='cm'><div class='card'><h2>Google Ads customer list</h2>"
            f"<p class='muted'>Build a Customer Match list in Google Ads account "
            f"<b>{esc(gads_id or 'not connected')}</b> from the people this page is "
            f"showing right now: {esc(ctx_range)}. Nothing is sent until you send it, "
            f"and no email, phone number or name ever leaves September unhashed.</p>")
    if error:
        head += f"<p class='crm-banner bad'>{esc(error)}</p>"
    if notice:
        head += f"<p class='crm-banner good'>{esc(notice)}</p>"
    if not gads_id:
        return head + ("<p class='muted'>This client has no Google Ads account "
                       "connected, so there is nowhere to send a list.</p></div></div>")
    if fenced:
        # Round 131: this client reads only some campaigns of the account, and
        # every customer list belongs to the whole account, so none is read,
        # sent to or labeled from here. The download stays: it formats this
        # CRM view as a file and reads nothing from the account.
        head += ("<p class='crm-banner warn'>This client reads only some campaigns of this Google Ads "
                 "account, so the account's customer lists are not read or changed from here: every list "
                 "belongs to the whole account. Make lists in Google Ads. The download below still formats "
                 "this CRM view as a file.</p>")
        scope_ok = False
    elif not scope_ok:
        head += ("<p class='crm-banner warn'>The signed in Google account has not "
                 "granted September the Data Manager permission, which is a separate "
                 "consent from Google Ads. Reconnect Google for this client and the "
                 "consent screen will ask for it; until then a list can be prepared "
                 "here but not sent.</p>")
    counted = (f"<p><b>{eligible:,}</b> of {considered:,} people in this view can be sent."
               + (f" {considered - eligible:,} cannot:" if rows else "")
               + "</p>" + (f"<ul class='ready'>{rows}</ul>" if rows else ""))
    if short:
        counted += (f"<p class='muted'><span class='warn'>&#9679;</span> Google will not "
                    f"let a Customer Match list be targeted until it has at least "
                    f"{MIN_MEMBERS_FOR_TARGETING} members. This list can still be created "
                    f"and added to over time; it simply will not serve yet.</p>")
    # Round 104: where these people go. A new list, or one of the account's
    # own Customer Match lists, so the same CRM label keeps feeding the same
    # list instead of a new copy every time.
    targets = sendable_lists(lists)
    target_select = ("<select name='list_id'><option value=''>A new list (named below)</option>"
                     + "".join(f"<option value='{esc(str(l['id']))}'>{esc(l['name'])} &middot; list {esc(str(l['id']))}</option>"
                               for l in targets)
                     + "</select>")
    type_select = ("<select name='customer_type'>"
                   + "".join(f"<option value='{esc(k)}'>{esc(label)}</option>" for k, label in CUSTOMER_TYPES)
                   + "</select>")
    form = (f"<form method='post' action='{esc(base_href)}'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<div class='cm-grid'>"
            f"<label>Send to<span class='cm-select'>{target_select}</span>"
            f"<small class='muted'>Choose an existing Customer Match list to add these people to it, "
            f"or leave it on a new list."
            + (" The account's lists could not be read just now, so only a new list is offered." if lists is None else "")
            + f"</small></label>"
            f"<label>What this list means to Google<span class='cm-select'>{type_select}</span>"
            f"<small class='muted'>Purchasers is what a new customer acquisition goal treats as existing customers. "
            f"One label per list; Google refuses conflicting labels on the same list.</small></label>"
            f"</div>"
            f"<div class='cm-grid'>"
            f"<label>List name (for a new list)<input name='list_name' maxlength='120' "
            f"placeholder='{esc(' · '.join(x for x in (maker, name, 'purchasers') if x), quote=True)}'></label>"
            f"<label>Membership duration (days)<input name='days' type='number' min='1' "
            f"max='{MAX_MEMBERSHIP_DAYS}' value='{DEFAULT_MEMBERSHIP_DAYS}'>"
            f"<small class='muted'>1 to {MAX_MEMBERSHIP_DAYS}. How long a person stays in "
            f"the list after they are added.</small></label>"
            f"</div>"
            f"<label class='cm-check'><input type='checkbox' name='remember' value='1'>"
            f"<span>Remember this view as a sync: {esc(filters_label or 'the current filters')} &rarr; the chosen list, "
            f"so it can be sent again with one click as the CRM changes.</span></label>"
            f"<label class='cm-check'><input type='checkbox' name='terms' value='1' required>"
            f"<span>This Google Ads account has accepted Google's Customer Match terms of "
            f"service, and these people gave consent for their data to be used this way. "
            f"Google requires both statements on every upload and neither is September's "
            f"to make.</span></label>"
            f"<div class='row'>"
            f"<button class='btn' name='action' value='validate'{'' if eligible else ' disabled'}>"
            f"Check with Google first</button> "
            f"<button class='btn primary' name='action' value='send'"
            f"{'' if (eligible and scope_ok) else ' disabled'}>Send "
            f"{eligible:,} {'person' if eligible == 1 else 'people'} to the chosen list</button>"
            f"</div></form>")
    # Round 105: the manual route while Data Manager consent is missing.
    # Any export in, Google's six columns out, hashed, with every drop
    # counted before the download; and the current view as the same CSV.
    formatter = (f"<h3>Format a file for an ad platform</h3>"
                 f"<p class='muted'>Drop any customer export here (CSV or .xlsx). The columns are matched by name, values are "
                 f"normalized to the platform's own rules (Google: Email, Phone, First Name, Last Name, Country, Zip; "
                 f"Meta: email, phone, fn, ln, zip, ct, st, country) and hashed, only the columns with data are written, "
                 f"and every row the platform would refuse is counted before you download. Rows the export flags as "
                 f"removed or merged are left out.</p>"
                 f"<form class='cm-file' data-cm-file action='{esc(base_href.split('?')[0].rsplit('/', 1)[0])}/customer-file' method='post' enctype='multipart/form-data'>"
                 f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
                 f"<div class='cm-grid'>"
                 f"<label>Customer export<input type='file' name='file' accept='.csv,.xlsx,text/csv' required></label>"
                 f"<label>For<span class='cm-select'><select name='platform'>"
                 f"<option value='google'>Google Ads customer list</option><option value='meta'>Meta custom audience</option></select></span>"
                 f"<small class='muted'>Only the columns the file actually carries are written. An email alone is a complete upload on both.</small></label>"
                 f"<label>Country for phone numbers without a country code<span class='cm-select'><select name='assume_country'>"
                 f"<option value='US'>United States (+1)</option><option value=''>None: leave local numbers out</option></select></span></label>"
                 f"</div>"
                 f"<label class='cm-check'><input type='checkbox' name='hashed' value='1' checked><span>Hash the values (SHA256) before download. Google accepts hashed uploads; unhashed stays on your machine only if you untick this.</span></label>"
                 f"<div class='row'><button class='btn' type='button' data-cm-check>Check the file</button>"
                 f"<button class='btn primary' type='button' data-cm-download disabled>Download the CSV</button></div>"
                 f"<div class='cm-file-out' data-cm-out aria-live='polite'></div></form>"
                 f"<p class='muted'>This CRM view, hashed, formatted for the platform you pick: "
                 f"<form method='post' action='{esc(base_href)}' style='display:inline'><input type='hidden' name='csrf' value='{esc(csrf)}'>"
                 f"<input type='hidden' name='platform' value='google'>"
                 f"<button class='btn' name='action' value='download'{'' if eligible else ' disabled'}>Google Ads, {eligible:,} {'person' if eligible == 1 else 'people'}</button></form> "
                 f"<form method='post' action='{esc(base_href)}' style='display:inline'><input type='hidden' name='csrf' value='{esc(csrf)}'>"
                 f"<input type='hidden' name='platform' value='meta'>"
                 f"<button class='btn' name='action' value='download'{'' if eligible else ' disabled'}>Meta, {eligible:,} {'person' if eligible == 1 else 'people'}</button></form></p>")
    saved = ""
    if syncs:
        saved = ("<h3>Saved syncs</h3><p class='muted'>Each one re reads its CRM filters and adds whoever "
                 "qualifies now to its list. Google keeps a person for the list's membership duration "
                 "from their latest upload.</p>"
                 "<div class='tablewrap'><table class='cm-table'><thead><tr><th>CRM view</th><th>List</th>"
                 "<th>Label</th><th>Last sent</th><th></th></tr></thead><tbody>")
        for y in syncs:
            saved += (f"<tr><td>{esc(str(y.get('label') or 'everyone'))}</td>"
                      f"<td>{esc(str(y.get('list_name') or ''))}<br><small class='muted'>list {esc(str(y.get('list_id') or ''))}</small></td>"
                      f"<td>{esc(str(y.get('customer_type') or '').replace('_', ' ').lower() or 'none')}</td>"
                      f"<td>{esc(str(y.get('last_at') or 'never'))}"
                      + (f"<br><small class='muted'>{int(y.get('last_sent') or 0):,} people</small>" if y.get('last_sent') else "")
                      + f"</td><td><form method='post' action='{esc(base_href)}'>"
                      f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
                      f"<input type='hidden' name='sync_id' value='{esc(str(y.get('id') or ''))}'>"
                      f"<input type='hidden' name='terms' value='1'>"
                      f"<button class='btn' name='action' value='resync'{'' if scope_ok else ' disabled'}>Send again now</button>"
                      f"</form></td></tr>")
        saved += "</tbody></table></div>"
    existing = ""
    if fenced:
        form = ""
    elif lists is None:
        existing = ("<p class='muted'>The account's existing lists could not be read "
                    "just now, so this cannot say whether one already covers these "
                    "people.</p>")
    elif lists:
        existing = ("<h3>Lists already in this account</h3><ul class='ready'>"
                    + "".join(f"<li><b>{esc(l['name'])}</b> &middot; "
                              f"{esc(str(l.get('type') or '').replace('_', ' ').lower())} "
                              f"&middot; list {esc(l['id'])}</li>" for l in lists[:12])
                    + "</ul>")
        # Round 104 live: the account already held Customer Match lists
        # uploaded by hand. Labeling one as purchasers is a Google Ads
        # write with the client's own credentials, no Data Manager consent
        # needed, and it is what a new customer acquisition goal reads.
        if targets:
            existing += (f"<form method='post' action='{esc(base_href)}' class='cm-label'>"
                         f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
                         f"<h4>Label an existing list</h4>"
                         f"<div class='cm-grid'>"
                         f"<label>List<span class='cm-select'><select name='label_list_id'>"
                         + "".join(f"<option value='{esc(str(l['id']))}'>{esc(l['name'])} &middot; list {esc(str(l['id']))}</option>" for l in targets)
                         + f"</select></span></label>"
                         f"<label>Label<span class='cm-select'><select name='label_customer_type'>"
                         + "".join(f"<option value='{esc(k)}'>{esc(label)}</option>" for k, label in CUSTOMER_TYPES if k)
                         + f"</select></span></label></div>"
                         f"<div class='row'><button class='btn' name='action' value='label'>Label the list</button></div></form>")
    history = ""
    if sends:
        history = "<h3>Sent from here</h3><div class='tablewrap'><table class='cm-table'><thead><tr><th>When</th><th>List</th><th>People</th><th>Google's answer</th><th></th></tr></thead><tbody>"
        for s in sends[:20]:
            status = s.get("status") or ""
            state = s.get("delivery_state") or ""
            # Round 137 (L31): every request of the send, together.
            answer = (esc({"accepted": "Accepted", "failed": "Failed", "partial": "Partly accepted",
                           "processing": "Processing", "unknown": "No answer yet", "sent": "Not checked yet"}.get(state, state))
                      if state else esc(status.replace("_", " ").title()) if status
                      else "<span class='muted'>not checked yet</span>")
            history += (f"<tr><td>{esc(str(s.get('at') or ''))}</td>"
                        f"<td>{esc(str(s.get('list_name') or ''))}<br>"
                        f"<small class='muted'>list {esc(str(s.get('list_id') or ''))}</small></td>"
                        f"<td class='num'>{int(s.get('sent') or 0):,}</td>"
                        f"<td>{answer}</td>"
                        f"<td><form method='post' action='{esc(base_href)}'>"
                        f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
                        f"<input type='hidden' name='request_id' value='{esc(str(s.get('request_id') or ''))}'>"
                        f"<button class='btn' name='action' value='status'>Check</button>"
                        f"</form></td></tr>")
        history += ("</tbody></table></div><p class='muted'>Google takes up to 24 hours to "
                    "process an upload, and sometimes about 30 minutes. Until it answers, "
                    "a send is neither a success nor a failure.</p>")
    return head + counted + form + formatter + saved + existing + history + "</div></div>" + CSS + JS


CSS = """
<style>
.cm .cm-grid { display:grid; grid-template-columns:1fr 1fr; gap:16px; margin:16px 0; }
.cm .cm-grid label, .cm .cm-check { display:grid; gap:6px; font-size:13px; }
.cm .cm-grid input, .cm .cm-grid select { padding:9px 10px; border:1px solid var(--line); border-radius:8px; background:var(--panel); color:var(--text); }
.cm .cm-check { display:flex; gap:9px; align-items:flex-start; margin:14px 0; font-size:13px; }
.cm .cm-check input { margin-top:3px; }
.cm .row { display:flex; gap:10px; flex-wrap:wrap; margin-top:14px; }
.cm .tablewrap { overflow-x:auto; }
.cm .cm-table { width:100%; border-collapse:collapse; font-size:13px; margin-top:8px; }
.cm .cm-table th { text-align:left; font-size:11px; text-transform:uppercase; letter-spacing:.4px; color:var(--muted); padding:8px; border-bottom:1px solid var(--line); }
.cm .cm-table td { padding:10px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
.cm .cm-table .num { text-align:right; font-variant-numeric:tabular-nums; }
.cm .cm-ms-send label { display:grid; gap:6px; font-size:13px; margin:12px 0; }
.cm .cm-ms-send .cm-select { display:block; min-width:0; }
.cm .cm-ms-send select { width:100%; }
.cm select { max-width:100%; padding:9px 10px; border:1px solid var(--line); border-radius:8px; background:var(--panel); color:var(--text); }
.cm .cm-table th[scope], .cm .cm-review th { width:38%; }
@media (max-width:700px){ .cm .cm-grid { grid-template-columns:1fr; } }
/* Round 927: a long option or label never pushes the page sideways at phone width. */
.cm .cm-grid > *, .cm .cm-grid .cm-select { min-width:0; }
.cm .cm-grid select, .cm .cm-grid input { max-width:100%; min-width:0; }
</style>
"""

JS = """
<script>(function(){
  var form=document.querySelector('[data-cm-file]'); if(!form) return;
  var out=form.querySelector('[data-cm-out]'), check=form.querySelector('[data-cm-check]'), dl=form.querySelector('[data-cm-download]');
  /* Round 927: a 401 or 403 page (a session that ended, or a stale form) is fixed by a reload, never by waiting. */
  var SIGNIN='Your session may have ended. Reload the page to check you are still signed in, then try again.';
  function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
  function body(stage){var fd=new FormData(form); fd.set('stage',stage); if(!form.querySelector('[name=hashed]').checked) fd.set('hashed','0'); return fd;}
  check.addEventListener('click', async function(){
    if(!form.querySelector('[name=file]').files.length){ out.innerHTML='<p class="crm-banner bad">Choose a file first.</p>'; return; }
    check.disabled=true; dl.disabled=true; out.innerHTML='<p class="muted">Reading the file…</p>';
    try{
      var r=await fetch(form.action,{method:'POST',credentials:'same-origin',body:body('check')});
      var j=null; try{ j=await r.json(); }catch(e){}
      /* Round 927: an answer that is not JSON (an error page, or the sign in page after a session ends) says a plain sentence. */
      if(!r.ok||!j){ out.innerHTML='<p class="crm-banner bad">'+esc((j&&j.error)||(j?'The check did not finish. Try again.':(r.status===401||r.status===403?SIGNIN:'The check could not be read. Try again in a minute.')))+'</p>'; return; }
      var reasons=Object.keys(j.reasons||{}).map(function(k){return '<li><b>'+j.reasons[k].toLocaleString()+'</b> '+esc(k.replace(/_/g,' '))+'</li>';}).join('');
      var mapped=Object.keys(j.mapping||{}).map(function(k){var v=j.mapping[k]; return esc(k.replace(/_/g,' '))+' ← '+esc(Array.isArray(v)?v.join(', '):v);}).join(' · ');
      out.innerHTML='<p><b>'+j.kept.toLocaleString()+'</b> of '+j.considered.toLocaleString()+' rows will be in the file.'+(reasons?' The rest:':'')+'</p>'+(reasons?'<ul class="ready">'+reasons+'</ul>':'')
        +'<p class="muted">Columns used: '+mapped+(j.unmapped&&j.unmapped.length?'. Left out: '+esc(j.unmapped.join(', ')):'')+'.'
        +(j.notes&&j.notes.phones_given_country?' '+j.notes.phones_given_country.toLocaleString()+' phone numbers were given +1 from the country you chose.':'')
        +(j.hashed?' Values are hashed.':' Values are NOT hashed.')+'</p>'
        +'<p class="muted">Columns written for '+esc(j.label||'')+': <b>'+esc((j.headers||[]).join(', '))+'</b>.</p>';
      dl.disabled=!j.kept;
    }catch(e){ out.innerHTML='<p class="crm-banner bad">The check did not reach September: '+esc(e.message)+'</p>'; }
    finally{ check.disabled=false; }
  });
  dl.addEventListener('click', async function(){
    dl.disabled=true;
    try{
      var r=await fetch(form.action,{method:'POST',credentials:'same-origin',body:body('download')});
      if(!r.ok){ var j=null; try{ j=await r.json(); }catch(e){} out.innerHTML+='<p class="crm-banner bad">'+esc((j&&j.error)||(r.status===401||r.status===403?SIGNIN:'The file could not be made just now. Try again in a minute.'))+'</p>'; return; }
      /* Round 927: a 200 that is not the file (a proxy or sign in page) is never saved as the customer list. */
      if((r.headers.get('Content-Type')||'').toLowerCase().indexOf('text/csv')!==0){ out.innerHTML+='<p class="crm-banner bad">The answer was not the file. Reload the page to check you are still signed in, then try again.</p>'; return; }
      var blob=await r.blob(); var name=((r.headers.get('Content-Disposition')||'').match(/filename=([^;]+)/)||[])[1]||'google-ads-customer-list.csv';
      var a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download=name; document.body.appendChild(a); a.click(); a.remove();
      var plat=form.querySelector('[name=platform]').value; out.innerHTML+='<p class="crm-banner good">Downloaded '+esc(name)+'. '+(plat==='meta'?'In Meta Ads Manager open Audiences, the custom audience, Edit, and upload it.':'In Google Ads open the list, Edit segment, Add more customers, and upload it.')+'</p>';
    }catch(e){ out.innerHTML+='<p class="crm-banner bad">The download did not reach September: '+esc(e.message)+'</p>'; }
    finally{ dl.disabled=false; }
  });
})();</script>
"""
