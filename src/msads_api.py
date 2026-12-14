"""Microsoft Advertising (Bing Ads API v13), plain REST (round 149).

Jefe: the Microsoft Ads connection gets exactly the Google Ads blueprint. This
module is the one place that speaks to Microsoft: sign in tokens, the
Customer Management reads the connect flow needs, the Campaign Management
reads the pipeline joins, and the Reporting service (submit, poll, download,
unzip, CSV parse). It follows src/extract.py's own doctrine: raw REST with
requests, no SDK. The old `bingads` package is SOAP, and SOAP is retired on
January 31, 2027; the newer `msads` SDK would add a dependency tree for what
is a handful of POSTs.
  https://learn.microsoft.com/en-us/advertising/guides/migrate-to-rest

Where Microsoft differs from Google, and what this module does about it:

  * Microsoft may hand back a NEW refresh token on every refresh and expects
    the old one to be discarded. Google never does. refresh() writes the
    newest token back to the same Secret Manager secret when it changed, at
    most once a day per secret (round 149 corrections, write_back): Microsoft
    does not revoke the old refresh token on use, so the stored one stays
    valid between writes.
      https://learn.microsoft.com/en-us/advertising/guides/authentication-oauth-get-tokens?view=bingads-13
      https://learn.microsoft.com/en-us/entra/identity-platform/refresh-tokens
  * A Microsoft Ads user may sign in with a Google account. Then the refresh
    token is Google's, it is refreshed at Google's token endpoint, and every
    Microsoft call carries `IdentityProvider: Google`.
      https://learn.microsoft.com/en-us/advertising/guides/authentication-oauth-consent?view=bingads-13
  * There is no query language: every metric is a report that is submitted,
    polled and downloaded as a zipped CSV.
      https://learn.microsoft.com/en-us/advertising/guides/reports?view=bingads-13
  * Money is plain currency (a decimal), never micros; rates are percents.

Errors are classified into the exception classes and words Google reads
already use (src/extract.py ExtractError, AuthFailure, _AUTH_WORDS): codes
105, 106, 109 and 2003 are the sign in failing; 117 and 4204 are rate limits
retried after Microsoft's documented wait and then failed as an ordinary
error; anything this module cannot read is an error, never empty data.
  https://learn.microsoft.com/en-us/advertising/guides/operation-error-codes?view=bingads-13

Never handles a credential's value outside Secret Manager reads and writes.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import csv
import datetime as dt
import io
import json
import logging
import re
import threading
import time
import zipfile
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import requests

from . import auth, config

_LOG = logging.getLogger(__name__)

# ------------------------------------------------------------------ addresses

MS_TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
MS_SCOPE = "https://ads.microsoft.com/msads.manage offline_access"
GOOGLE_TOKEN_URL = auth.GOOGLE_TOKEN_URL
CUSTOMER_URL = "https://clientcenter.api.bingads.microsoft.com/CustomerManagement/v13"
CAMPAIGN_URL = "https://campaign.api.bingads.microsoft.com/CampaignManagement/v13"
REPORTING_URL = "https://reporting.api.bingads.microsoft.com/Reporting/v13"
# Round 179: Ad Insight, read only. ApplyRecommendations and
# SetAutoApplyOptInStatus are never called (parity map, safety rule 4).
ADINSIGHT_URL = "https://adinsight.api.bingads.microsoft.com/AdInsight/v13"
# UNVERIFIED: Microsoft's SubmitGenerateReport page renders only the SOAP
# contract. This REST address is inferred from the documented Poll address
# (.../Reporting/v13/GenerateReport/Poll). Confirm on the first sandbox call
# (round 149 data map, section 4 and section 15 item 3).
#   https://learn.microsoft.com/en-us/advertising/reporting-service/submitgeneratereport?view=bingads-13
SUBMIT_URL = REPORTING_URL + "/GenerateReport/Submit"
#   https://learn.microsoft.com/en-us/advertising/reporting-service/pollgeneratereport?view=bingads-13
POLL_URL = REPORTING_URL + "/GenerateReport/Poll"

# ------------------------------------------------------------------ secrets
# Names only; values live in Secret Manager (round 149 contract).
SECRET_DEV_TOKEN = "msads-developer-token"
SECRET_CLIENT_ID = "msads-client-id"
SECRET_CLIENT_SECRET = "msads-client-secret"
# The agency manager sign in, named the way Google's agency token is
# (config.SECRET_GADS_AGENCY_REFRESH = "gads-agency-refresh-token") with
# msads in place of gads. Builder A records the exact name; agency_secret_name
# is the one place that builds it.
SECRET_AGENCY_REFRESH = "msads-agency-refresh-token"
SECRET_USER_REFRESH = "msads-user-refresh-token"
AGENCY_DOC = ("agency", "microsoft_ads")


def client_secret_name(slug: str) -> str:
    """Per client refresh token (client mode). Microsoft and Google identity
    sign ins both store here; identity_provider on the connection says which."""
    return f"msads-refresh-{slug}"


def agency_secret_name(agency_org: str | None = None) -> str:
    """The agency manager refresh token. September's own (no org, or the
    default org) is the one secret Google's twin mirrors; another agency's
    sign in is suffixed with its org id, so two agencies never share one."""
    org = re.sub(r"[^A-Za-z0-9_-]", "", str(agency_org or ""))
    # "__agency__" is how the portal names September's own manager sign in
    # (round 149 lead merge): the same secret as no org.
    return SECRET_AGENCY_REFRESH if not org or org in ("default", "__agency__") else f"{SECRET_AGENCY_REFRESH}-{org}"


# ------------------------------------------------------------------ errors

AUTH_CODES = {105: "InvalidCredentials", 106: "UserIsNotAuthorized", 109: "AuthenticationTokenExpired",
              2003: "ReportingServiceAccountNotAuthorized"}
# code: (name, documented wait in seconds, attempts in all)
RATE_CODES = {117: ("CallRateExceeded", 60, 3), 4204: ("BulkServiceNoMoreCallsPermittedForTheTimePeriod", 900, 2)}
RETRYABLE_HTTP = {429, 500, 502, 503, 504}
PLATFORM = "microsoft_ads"   # the run_log and ExtractError name, as "google_ads" is Google's


class MsadsError(RuntimeError):
    """One Microsoft answer that is not data. `kind` is "auth" (the sign in:
    105, 106, 109, 2003, or the token endpoint refusing it), "rate" (117,
    4204 after the documented waits), or "error" (anything else, including a
    body that cannot be read). str() carries Microsoft's own code name, which
    is what src/extract.py's _AUTH_WORDS matches."""

    def __init__(self, message: str, *, code: int | None = None, error_code: str = "", status: int | None = None,
                 tracking_id: str = "", kind: str = "error"):
        self.code, self.error_code, self.status, self.tracking_id, self.kind = code, error_code, status, tracking_id, kind
        bits = [f"Microsoft Ads error {code} {error_code}".strip() if code is not None or error_code else
                "Microsoft Ads error"]
        if status is not None:
            bits.append(f"(HTTP {status})")
        text = " ".join(bits) + f": {message}"
        if tracking_id:
            text += f" (TrackingId {tracking_id})"
        super().__init__(text[:900])


class MsadsSetupError(MsadsError):
    """September's own setup failed, not a client's sign in: the identity
    platform refused the app's client secret (invalid_client, AADSTS7000215
    "invalid client secret", AADSTS7000222 "the client secret has expired").
    No client is marked signed out; September's own channel is told once
    (alert_setup). src/extract.py maps it to SetupFailure, which is never an
    AuthFailure.
      https://learn.microsoft.com/en-us/entra/identity-platform/reference-error-codes"""

    def __init__(self, message: str, **kw):
        kw["kind"] = "setup"
        super().__init__(message, **kw)


# What a token endpoint says when the APP's credential is wrong (Microsoft
# identity platform codes; "invalid_client" is the OAuth word both Microsoft
# and Google use for it). Matched before any sign in word.
SETUP_WORDS = ("invalid_client", "AADSTS7000215", "AADSTS7000222")
BUSY_TEXT = "Microsoft is busy, try again in a minute."


def _errors_in(body) -> list[dict]:
    """Every {Code, ErrorCode, Message} in a Microsoft fault body, wherever it
    sits. REST fault JSON is not shown on the operation pages; the SOAP data
    contracts name the lists (ApiFaultDetail: BatchErrors, OperationErrors;
    AdApiFaultDetail: Errors; responses: PartialErrors), so this looks in all
    of them rather than guessing one shape.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/apifaultdetail?view=bingads-13
      https://learn.microsoft.com/en-us/advertising/customer-management-service/adapifaultdetail?view=bingads-13
    """
    out: list[dict] = []
    if isinstance(body, dict):
        for key in ("OperationErrors", "BatchErrors", "Errors", "PartialErrors"):
            for e in body.get(key) or []:
                if isinstance(e, dict):
                    out.append(e)
        for v in body.values():
            if isinstance(v, dict):
                out.extend(_errors_in(v))
    return out


def _code(e: dict) -> int | None:
    try:
        return int(str(e.get("Code")).strip())
    except (TypeError, ValueError):
        return None


def classify(status: int, text: str, tracking_id: str = "") -> MsadsError:
    """The MsadsError for one failed answer (pure)."""
    try:
        body = json.loads(text) if text else None
    except ValueError:
        body = None
    errs = _errors_in(body)
    for e in errs:
        c = _code(e)
        if c in AUTH_CODES:
            return MsadsError(str(e.get("Message") or "")[:400], code=c, error_code=str(e.get("ErrorCode") or AUTH_CODES[c]),
                              status=status, tracking_id=tracking_id, kind="auth")
    for e in errs:
        c = _code(e)
        if c in RATE_CODES:
            return MsadsError(str(e.get("Message") or "")[:400], code=c, error_code=str(e.get("ErrorCode") or RATE_CODES[c][0]),
                              status=status, tracking_id=tracking_id, kind="rate")
    if errs:
        e = errs[0]
        return MsadsError(str(e.get("Message") or "")[:400], code=_code(e), error_code=str(e.get("ErrorCode") or ""),
                          status=status, tracking_id=tracking_id)
    if status == 401:
        return MsadsError(text[:300] or "unauthorized", status=status, tracking_id=tracking_id, kind="auth",
                          code=109, error_code="AuthenticationTokenExpired")
    return MsadsError(text[:300] or "no readable answer", status=status, tracking_id=tracking_id)


_SETUP_TOLD: set = set()


def setup_alert_text(exc: BaseException) -> str:
    return (":rotating_light: Microsoft Ads: the platform's own app credential was refused, so no Microsoft Ads "
            "client is being read. No client's sign in is at fault and none was marked signed out. Make a new "
            "client secret on the app registration in Microsoft Entra and store it as msads-client-secret (or fix "
            f"google-oauth-client for Google sign ins); reads resume on the next run.\n{str(exc)[:400]}")


def alert_setup(exc: BaseException, *, day: str | None = None) -> bool:
    """Tell September's own channel that the app credential failed (Sec N4).
    Once per UTC day through notify.offer's outbox (an event is delivered
    once to each destination, across runs and instances). In this process it
    is offered again on each call until an offer finishes (round 463), then
    not again that day. Never raises; True when offered on this call."""
    day = day or dt.datetime.now(dt.timezone.utc).date().isoformat()
    kind = "google" if "google-oauth-client" in str(exc) else "microsoft"
    key = f"{kind}:{day}"
    if key in _SETUP_TOLD:
        return False
    try:
        from . import notify
        out = notify.offer("msads-setup-" + notify.event_id("msads", "app-credential", kind, day),
                           setup_alert_text(exc), None)
        # Round 463 (review R460-8, the cause of Codex C452-1): only a finished
        # offer stops the next one. A failed, open or busy one is offered again
        # with the same event id; the outbox never sends a destination the
        # same event twice and tries a failed one at most every RETRY_AFTER.
        if isinstance(out, dict) and out.get("state") in notify.FINAL:
            _SETUP_TOLD.add(key)
        return True
    except Exception:  # noqa: BLE001 - alerting never breaks a run
        return False


# ------------------------------------------------------------------ time zones
# Microsoft names an account's time zone with its own TimeZoneType enum, not
# IANA. Mapping from Microsoft's published table for Scripts, plus the
# reporting enum spellings that differ from it (keys are compared with case,
# spaces and punctuation removed, so "MountainTime_US_Canada" and
# "MountainTimeUSCanada" are one key).
#   https://learn.microsoft.com/en-us/advertising/scripts/concepts/timezone-mapping
#   https://learn.microsoft.com/en-us/advertising/guides/time-zones?view=bingads-13
_TZ = {
    "AbuDhabiMuscat": "Asia/Dubai", "Adelaide": "Australia/Adelaide", "Alaska": "America/Anchorage",
    "Almaty_Novosibirsk": "Asia/Novosibirsk", "AmsterdamBerlinBernRomeStockholmVienna": "Europe/Berlin",
    "Arizona": "America/Phoenix", "AstanaDhaka": "Asia/Almaty", "AthensIslandanbulMinsk": "Europe/Minsk",
    # Reporting spelling only, not on the Scripts table: Athens, Bucharest,
    # Istanbul. Europe/Athens is the zone Windows names for it (GTB).
    "AthensBuckarestIstanbul": "Europe/Athens",
    "AtlanticTimeCanada": "America/Halifax", "AucklandWellington": "Pacific/Auckland", "Azores": "Atlantic/Azores",
    "Baghdad": "Asia/Baghdad", "BakuTbilisiYerevan": "Asia/Baku", "BangkokHanoiJakarta": "Asia/Bangkok",
    "BeijingChongqingHongKongUrumqi": "Asia/Shanghai", "BelgradeBratislavaBudapestLjubljanaPrague": "Europe/Budapest",
    "BogotaLimaQuito": "America/Bogota", "Brasilia": "America/Sao_Paulo", "Brisbane": "Australia/Brisbane",
    "BrusselsCopenhagenMadridParis": "Europe/Paris", "Bucharest": "Europe/Bucharest",
    "BuenosAiresGeorgetown": "America/Argentina/Buenos_Aires", "Cairo": "Africa/Cairo",
    "CanberraMelbourneSydney": "Australia/Sydney", "CapeVerdeIsland": "Atlantic/Cape_Verde",
    "CaracasLaPaz": "America/Caracas", "CasablancaMonrovia": "Africa/Casablanca", "CentralAmerica": "America/Guatemala",
    "CentralTimeUSCanada": "America/Chicago", "ChennaiKolkataMumbaiNewDelhi": "Asia/Kolkata",
    "ChihuahuaLaPazMazatlan": "America/Chihuahua", "Darwin": "Australia/Darwin", "EasternTimeUSCanada": "America/New_York",
    "Ekaterinburg": "Asia/Yekaterinburg", "FijiKamchatkaMarshallIsland": "Pacific/Fiji", "Greenland": "America/Nuuk",
    "GreenwichMeanTimeDublinEdinburghLisbonLondon": "Europe/London",
    "GuadalajaraMexicoCityMonterrey": "America/Mexico_City", "GuamPortMoresby": "Pacific/Port_Moresby",
    "HararePretoria": "Africa/Harare", "Hawaii": "Pacific/Honolulu", "HelsinkiKyivRigaSofiaTallinnVilnius": "Europe/Kyiv",
    "Hobart": "Australia/Hobart", "IndianaEast": "America/Indiana/Indianapolis",
    # The table writes GMT-12; the IANA name for UTC minus twelve is Etc/GMT+12.
    "InternationalDateLineWest": "Etc/GMT+12",
    "IrkutskUlaanBataar": "Asia/Irkutsk", "IslandamabadKarachiTashkent": "Asia/Tashkent", "Jerusalem": "Asia/Jerusalem",
    "Kabul": "Asia/Kabul", "Kathmandu": "Asia/Kathmandu", "Krasnoyarsk": "Asia/Krasnoyarsk",
    "KualaLumpurSingapore": "Asia/Singapore", "KuwaitRiyadh": "Asia/Riyadh",
    "MagadanSolomonIslandNewCaledonia": "Asia/Magadan", "SolomonIslandNewCaledonia": "Asia/Magadan",
    "MidAtlantic": "America/Noronha", "MidwayIslandand_Samoa": "Pacific/Apia", "MidwayIslandAndSamoa": "Pacific/Apia",
    "MoscowStPetersburgVolgograd": "Europe/Moscow", "MountainTime_US_Canada": "America/Denver",
    "Nairobi": "Africa/Nairobi", "Newfoundland": "America/St_Johns", "Newfoundland and Labrador": "America/St_Johns",
    "Nukualofa": "Pacific/Tongatapu", "OsakaSapporoTokyo": "Asia/Tokyo", "PacificTimeUSCanadaTijuana": "America/Los_Angeles",
    "Perth": "Australia/Perth", "Rangoon": "Asia/Yangon", "Yangon": "Asia/Yangon", "Santiago": "America/Santiago",
    "SarajevoSkopjeWarsawZagreb": "Europe/Warsaw", "Saskatchewan": "America/Regina", "Seoul": "Asia/Seoul",
    "SriJayawardenepura": "Asia/Colombo", "Taipei": "Asia/Taipei", "Tehran": "Asia/Tehran",
    "Vladivostok": "Asia/Vladivostok", "WestCentralAfrica": "Africa/Lagos", "Yakutsk": "Asia/Yakutsk",
}


def _tzkey(name: str) -> str:
    return re.sub(r"[^a-z]", "", str(name or "").lower().replace("timezone.", ""))


IANA_OF = {_tzkey(k): v for k, v in _TZ.items()}


def iana(time_zone: str) -> str:
    """The IANA zone of a Microsoft TimeZoneType name. An unknown name raises:
    a guessed zone would put a day's spend on the wrong date."""
    zone = IANA_OF.get(_tzkey(time_zone))
    if not zone:
        raise ValueError(f"unknown Microsoft Ads time zone {str(time_zone)[:60]!r}")
    return zone


def account_today(time_zone: str, now: dt.datetime | None = None) -> dt.date:
    """Today on the account's own calendar."""
    from zoneinfo import ZoneInfo
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(ZoneInfo(iana(time_zone))).date()


# ------------------------------------------------------------------ the client record

_TRUTHY = {"true", "yes", "y", "1"}


def digits(value) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def clients(rows: list[dict]) -> list[dict]:
    """The clients the Microsoft Ads run reads: an msads block that is
    enabled and names an account. A client without one is skipped, the way
    registry.for_platform skips a client without Google Ads."""
    # Round 497: never a sample workspace (registry.is_sample); its account is made up.
    return [c for c in rows or [] if str(c.get("msads_enabled") or "").strip().lower() in _TRUTHY
            and digits(c.get("msads_account_id"))
            and not (c.get("sample") is True or str(c.get("sample") or "").strip().lower() in _TRUTHY)]


@dataclass
class Identity:
    cache_key: str        # the access token cache key; ends with -<slug> for a client's own sign in
    secret_ref: str       # Secret Manager name (optionally pinned to a version)
    provider: str         # "microsoft" or "google"
    customer_id: str      # the CustomerId header
    account_id: str       # the CustomerAccountId header and every AccountId
    slug: str = ""
    mode: str = ""        # client, mcc or user (as resolve_identity read it)
    owner: tuple | None = None   # where the secret's rotation stamp and pin live (owner_of)


def provider_of(value) -> str:
    return "google" if str(value or "").strip().lower() == "google" else "microsoft"


def resolve_identity(client: dict) -> Identity:
    """WHICH credential and headers a flat client gets. Pure, like
    auth.resolve_gads_identity, and with the same refusal rule: a record that
    does not say how it is reached is refused by name, never guessed.

    Modes mirror Google's: "client" (that client's own sign in,
    msads-refresh-<slug>), "mcc" (September's agency manager sign in; also
    spelled "agency" or "manager"), "user" (one pooled personal sign in).
    The CustomerId header is the manager the sign in goes through when there
    is one, else the customer that owns the account."""
    slug = str(client.get("client_slug") or "")
    mode = str(client.get("msads_mode") or "").strip().lower()
    account = digits(client.get("msads_account_id"))
    owner = digits(client.get("msads_customer_id"))
    manager = digits(client.get("msads_manager_customer_id"))
    provider = provider_of(client.get("msads_identity_provider"))
    if not account:
        raise auth.UnresolvedIdentityError(f"{slug or 'a client'}: msads_account_id is empty; nothing to read.")
    org = str(client.get("org_id") or "")
    if mode == "client":
        ref = str(client.get("msads_secret_ref") or "") or client_secret_name(slug)
        return Identity(ref, ref, provider, manager or owner, account, slug, "client", owner_of(_base(ref), org))
    if mode in ("mcc", "agency", "manager"):
        if not manager:
            raise auth.UnresolvedIdentityError(
                f"{slug}: msads_mode is {mode} and msads_manager_customer_id is empty. Manager access with no "
                "manager named would go out with no CustomerId Microsoft accepts. Reconnect Microsoft Ads in the "
                "portal to record how the account is reached.")
        ref = agency_secret_name(client.get("msads_agency_org"))
        return Identity(ref, ref, provider, manager, account, slug, "mcc", owner_of(ref))
    if mode == "user":
        return Identity(SECRET_USER_REFRESH, SECRET_USER_REFRESH, provider, manager or owner, account, slug, "user")
    raise auth.UnresolvedIdentityError(
        f"{slug or 'a client'}: msads_mode is {mode!r}; expected client, mcc or user. No credential was chosen. "
        "Reconnecting Microsoft Ads in the portal records the mode.")


def identity(client: dict) -> Identity:
    """resolve_identity, plus what can only be read at read time. Round 149
    corrections (Sec S6): a manager mode client reads with the AGENCY's sign
    in, so its identity provider is the agency connection's, read now, never
    the copy an assignment wrote: an agency that signs in again with the other
    identity moves every manager mode client with it."""
    ident = resolve_identity(client)
    if ident.mode == "mcc":
        ident.provider = _agency_provider(client.get("msads_agency_org"), default=ident.provider)
    return ident


# ------------------------------------------------------------------ tokens

TOKEN_TTL_SECONDS = 50 * 60   # under Microsoft's (and Google's) one hour access token
_ROTATED: dict[str, str] = {}  # pinned ref -> the newer pinned ref this process wrote


def _current_ref(ref: str) -> str:
    seen = set()
    while ref in _ROTATED and ref not in seen:
        seen.add(ref)
        ref = _ROTATED[ref]
    return ref


def _add_secret_version(name: str, value: str) -> str:
    """Write a new version of an existing secret; returns "<name>/versions/<n>".
    The service account holds versions.add (scripts/deploy.sh, the custom
    secret writer role)."""
    from google.cloud import secretmanager
    c = secretmanager.SecretManagerServiceClient()
    version = c.add_secret_version(parent=f"projects/{config.GCP_PROJECT}/secrets/{name}",
                                   payload={"data": value.encode()}, timeout=10)
    number = str(version.name).rsplit("/", 1)[-1]
    if not number.isdigit():
        raise RuntimeError("Secret Manager did not return a version")
    return f"{name}/versions/{number}"


# --- rotation: where a secret's stamp and pin live, and the conditional write
# Round 149 corrections (Tech S2, Sec S5). Microsoft hands back a new refresh
# token on almost every refresh, so "write back only when it changed" wrote a
# new secret version on almost every refresh (25 or more a day per client,
# never removed). Microsoft's identity platform documents that the old token
# is NOT revoked when it is used, and that a refresh token lives 90 days by
# default (24 hours only for single page apps and email one time passcodes,
# neither of which this is):
#   "Refresh tokens replace themselves with a fresh token upon every use. The
#    Microsoft identity platform doesn't revoke old refresh tokens when used
#    to fetch new access tokens."
#   https://learn.microsoft.com/en-us/entra/identity-platform/refresh-tokens
#   (read Oct 5 2026)
# So a rotated token is written back at most once every ROTATE_EVERY_SECONDS
# per secret. The newest STORED token is then at most a day older than the
# newest issued one and stays valid: every stored token is one Microsoft
# issued and did not revoke, and it is replaced long before 90 days. The same
# page asks apps to delete the old token once a new one is acquired; keeping
# it for up to a day is the price of not adding a version on every refresh.
# The stamp ({"name": <secret>, "at": <ISO time>}) sits on the record that
# owns the secret, beside its secret_ref, and is written in the same
# conditional update that moves a pinned secret_ref forward. It is keyed by
# the secret's name, so a record that now names another secret is never
# throttled by an old stamp. Never a Secret Manager label (labels are
# readable by anyone who can list secrets).

ROTATE_EVERY_SECONDS = 24 * 3600
CLIENTS = "clients"                      # store.COLLECTION
_CLIENT_PREFIX = "msads-refresh-"
_clock_now = time.time                   # injectable for tests


def _base(ref: str) -> str:
    return str(ref or "").split("/versions/")[0]


def _version(ref: str, base: str) -> int:
    """The version number of `ref` when it pins a version of `base`, else 0."""
    ref = str(ref or "")
    if not ref.startswith(base + "/versions/"):
        return 0
    n = ref.rsplit("/", 1)[-1]
    return int(n) if n.isdigit() else 0


def owner_of(base: str, org_id: str = "") -> tuple | None:
    """(document path, block) of the record that owns a secret: where its
    rotation stamp and its pinned secret_ref live. A client's own sign in is
    its client record's msads block; an agency connection's is
    orgs/<oid>/connections/<cid>; September's manager sign in is the agency
    doc. None for a secret no record owns (the pooled user secret, another
    agency's suffixed manager secret, both unused today): those are written
    back on every rotation, as before."""
    base = str(base or "")
    if base.startswith(_CLIENT_PREFIX) and len(base) > len(_CLIENT_PREFIX):
        return (CLIENTS, base[len(_CLIENT_PREFIX):]), "msads"
    m = re.fullmatch(r"conn-msads-([A-Za-z0-9_-]{1,64})", base)
    if m:
        return (("orgs", org_id, "connections", m.group(1)), "") if org_id else None
    if base == SECRET_AGENCY_REFRESH:
        return AGENCY_DOC, ""
    return None


def _db():   # injectable for tests
    from . import store
    return store.db()


def _doc(path: tuple):
    ref = _db()
    for i in range(0, len(path), 2):
        ref = ref.collection(path[i]).document(path[i + 1])
    return ref


def _precondition(stamp):
    """The same precondition portal/atomic_store.py sends. Duplicated here
    because the pipeline image ships src/ only."""
    try:
        from google.cloud.firestore_v1 import LastUpdateOption
    except Exception:  # noqa: BLE001 - the library is not loadable here (tests only)
        return {"last_update_time": stamp}
    return LastUpdateOption(stamp)


def _change(ref, update, *, tries: int = 6):
    """Compare and set on one document (portal/atomic_store.change's rule):
    update(current or None) -> (fields to write or None, result). The write
    carries the read's update_time, so anything written in between makes it
    fail and the update is judged again on the new state."""
    for _ in range(tries):
        snap = ref.get()
        held = copy.deepcopy(snap.to_dict()) if getattr(snap, "exists", False) else None
        body, result = update(held)
        if body is None:
            return result
        stamp = getattr(snap, "update_time", None)
        if stamp is None:
            raise RuntimeError("the store does not support conditional writes")
        try:
            ref.update(body, option=_precondition(stamp))
            return result
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("Conflict", "FailedPrecondition", "Aborted"):
                raise
    raise RuntimeError("the record kept changing")


def mark_account_auth(slug: str, account_id: str, note: str = "", since: str = "") -> bool:
    """Round 152b: store.mark_auth for an account a client reads beside its
    main one (an entry of msads.accounts): its sign in failed (a note) or
    works again (""). Written by compare and set on the client record, so an
    assignment written in between is never lost; an entry that is no longer
    there is left alone. True when an entry was changed."""
    from . import store
    want = digits(account_id)
    at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    def upd(cur):
        block = dict((cur or {}).get("msads") or {})
        entries = block.get("accounts")
        if not want or not isinstance(entries, list):
            return None, False
        out, hit = [], False
        for x in entries:
            if isinstance(x, dict) and digits(x.get("account_id")) == want:
                x = {**x, "auth_failed_at": at if note else "", "auth_note": str(note or "")[:500]}
                if not note:
                    x["auth_failed_since"] = ""
                elif since:
                    x["auth_failed_since"] = str(since)
                hit = True
            out.append(x)
        if not hit:
            return None, False
        return {"msads": {**block, "accounts": out}, "updated_at": at}, True
    return bool(_change(_doc((store.COLLECTION, str(slug))), upd))


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")


def _stamp_age(block: dict, base: str, now: float) -> float | None:
    st = block.get("secret_rotated") if isinstance(block.get("secret_rotated"), dict) else {}
    if str(st.get("name") or "") != base:
        return None
    try:
        at = dt.datetime.fromisoformat(str(st.get("at") or "")).timestamp()
    except ValueError:
        return None
    return now - at


def _block_of(doc: dict, name: str) -> dict:
    return dict((doc or {}).get(name) or {}) if name else dict(doc or {})


def _owner_state(owner: tuple, base: str) -> tuple[bool, str]:
    """(is a write back due, the secret_ref the owner names now). An
    unreadable or missing owner record is due: correctness first, the write
    is what keeps the newest token stored."""
    path, name = owner
    try:
        snap = _doc(path).get()
        doc = (snap.to_dict() or {}) if getattr(snap, "exists", False) else None
    except Exception:  # noqa: BLE001
        return True, ""
    if doc is None:
        return True, ""
    block = _block_of(doc, name)
    age = _stamp_age(block, base, _clock_now())
    return (age is None or age < 0 or age >= ROTATE_EVERY_SECONDS), str(block.get("secret_ref") or "")


def _forward(refs_holder: dict, base: str, new_ref: str) -> bool:
    """Move a pinned secret_ref to new_ref only when it pins an OLDER version
    of the same secret. A record that names another secret (reassigned, or a
    new sign in) or a newer version is left exactly as it is."""
    cur = str(refs_holder.get("secret_ref") or "")
    if 0 < _version(cur, base) < _version(new_ref, base):
        refs_holder["secret_ref"] = new_ref
        return True
    return False


def _record_rotation(owner: tuple, base: str, new_ref: str) -> str:
    """One conditional update on the owning record: the rotation stamp and,
    when its secret_ref pins an older version of this secret, the move to
    the new one. Returns "moved", "stamped" or "gone". Never raises."""
    path, name = owner
    at = _iso(_clock_now())

    def upd(cur):
        if cur is None:
            return None, "gone"
        block = _block_of(cur, name)
        moved = _forward(block, base, new_ref)
        block["secret_rotated"] = {"name": base, "at": at}
        if name:
            return {name: block}, ("moved" if moved else "stamped")
        out = {"secret_rotated": block["secret_rotated"]}
        if moved:
            out["secret_ref"] = block["secret_ref"]
        return out, ("moved" if moved else "stamped")
    try:
        return _change(_doc(path), upd)
    except Exception as e:  # noqa: BLE001 - the token is stored; the next rotation stamps it
        print(f"msads: rotation of {base} stored but not recorded ({type(e).__name__})")
        return "gone"


def _repoint_connection(slug: str, old_ref: str, new_ref: str) -> None:
    """A client that reads through a secret another record owns (an agency
    connection's pinned version) follows a rotation: one conditional update
    on the client record, which moves its secret_ref (and an extra account's)
    only while it still pins an older version of the same secret. A
    reassignment or a reconnect in between is never overwritten (Sec S5).
    Best effort; never raises."""
    if not slug:
        return
    base = _base(new_ref)

    def move(cur):
        if cur is None:
            return None, False
        block = dict(cur.get("msads") or {})
        moved = _forward(block, base, new_ref)
        extras = [dict(x) for x in block.get("accounts") or [] if isinstance(x, dict)]
        if any([_forward(x, base, new_ref) for x in extras]):
            block["accounts"], moved = extras, True
        return ({"msads": block}, True) if moved else (None, False)
    try:
        _change(_doc((CLIENTS, slug)), move)
    except Exception:  # noqa: BLE001 - the token still works; the next run tries again
        pass


# Injectable for tests: the secret writer and the reading client's repointer.
secret_writer = _add_secret_version
on_rotate = _repoint_connection


def write_back(secret_ref: str, new_token: str, slug: str = "", owner: tuple | None = None) -> str | None:
    """Store a rotated refresh token as a new version of the same secret, at
    most once every ROTATE_EVERY_SECONDS per secret (see above). The
    process's own caches read it at once; the owning record is stamped and
    moved forward in one conditional update; a client reading through a
    secret another record owns follows it. When the write is not due, a
    pinned reader still moves to the newest version its owner names, so no
    reader stays behind. Returns the new versioned ref, or None when nothing
    was written (not due, or the write failed: the access token in hand still
    works and Microsoft does not revoke the old refresh token on use)."""
    base = _base(secret_ref)
    pinned = "/versions/" in secret_ref
    reader_is_owner = owner is not None and tuple(owner[0]) == (CLIENTS, slug)
    if owner is not None:
        due, pin = _owner_state(owner, base)
        if not due:
            if pinned and _version(pin, base) > _version(secret_ref, base):
                _ROTATED[secret_ref] = pin
                if slug and not reader_is_owner:
                    on_rotate(slug, secret_ref, pin)
            return None
    try:
        new_ref = secret_writer(base, new_token)
    except Exception as e:  # noqa: BLE001
        print(f"msads: rotated refresh token for {base} not stored ({type(e).__name__}); the old one is kept")
        return None
    stamp = (new_token, time.time() + auth.SECRET_TTL_SECONDS)
    auth._secret_cache[base] = stamp            # noqa: SLF001 - the shared secret cache
    auth._secret_cache[new_ref] = stamp         # noqa: SLF001
    if pinned:
        _ROTATED[secret_ref] = new_ref
    if owner is not None:
        _record_rotation(owner, base, new_ref)
    if pinned and slug and not reader_is_owner:
        on_rotate(slug, secret_ref, new_ref)
    return new_ref


def _setup_failure(text: str) -> bool:
    return any(w in text for w in SETUP_WORDS)


def refresh(secret_ref: str, provider: str, slug: str = "", owner: tuple | None = None) -> str:
    """An access token from the stored refresh token. Microsoft identity:
    login.microsoftonline.com with the msads.manage scope; Google identity:
    Google's token endpoint with the platform's Google OAuth client. A
    refresh token that came back different is written back (write_back
    decides whether it is due). An app credential the endpoint refuses is
    MsadsSetupError, never a client's sign in (Sec N4)."""
    ref = _current_ref(secret_ref)
    old = auth.get_secret(ref)
    if provider == "google":
        oauth = json.loads(auth.get_secret(config.SECRET_GOOGLE_OAUTH_CLIENT))
        url, data = GOOGLE_TOKEN_URL, {"client_id": oauth["client_id"], "client_secret": oauth["client_secret"],
                                       "refresh_token": old, "grant_type": "refresh_token"}
    else:
        url, data = MS_TOKEN_URL, {"client_id": auth.get_secret(SECRET_CLIENT_ID),
                                   "client_secret": auth.get_secret(SECRET_CLIENT_SECRET),
                                   "refresh_token": old, "grant_type": "refresh_token", "scope": MS_SCOPE}
    resp = requests.post(url, data=data, timeout=_timeout(30))
    try:
        body = resp.json()
    except ValueError:
        body = None
    who = "Google" if provider == "google" else "Microsoft"
    if not isinstance(body, dict) or not body.get("access_token"):
        err = str(body.get("error", "") or "") if isinstance(body, dict) else ""
        desc = body.get("error_description", "") if isinstance(body, dict) else (getattr(resp, "text", "") or "")[:200]
        text = f"{who} token refresh for Microsoft Ads failed: {err} {str(desc)[:300]}".strip()
        if _setup_failure(f"{err} {desc}"):
            app = "Microsoft Ads app (msads-client-secret)" if provider != "google" else \
                "Google sign in app (google-oauth-client)"
            raise MsadsSetupError(f"{who} refused the platform's {app}: {err} {str(desc)[:200]}".strip(),
                                  status=getattr(resp, "status_code", None))
        if _remaining() is not None and getattr(resp, "status_code", 0) in (429, 503):
            raise MsadsError(BUSY_TEXT, status=resp.status_code, kind="rate")
        # invalid_grant (expired, revoked) is in extract._AUTH_WORDS: the
        # sign in failed, the connection is marked and the agency is told.
        raise RuntimeError(text)
    new = body.get("refresh_token")
    if new and new != old:
        write_back(ref, new, slug, owner)
    return body["access_token"]


def token_for(ident: Identity) -> str:
    """Cached per identity in auth's token cache, so auth.forget_client (a
    reconnect's pull) drops a client's Microsoft token with its Google one."""
    cache = auth._google_token_cache  # noqa: SLF001
    token, exp = cache.get(ident.cache_key, (None, 0.0))
    if token is None or time.time() > exp:
        token = refresh(ident.secret_ref, ident.provider, ident.slug, ident.owner)
        cache[ident.cache_key] = (token, time.time() + TOKEN_TTL_SECONDS)
    return token


def _agency_provider(agency_org: str | None, default: str = "microsoft") -> str:
    """The identity provider of the agency manager sign in, read from the
    agency doc now. `default` when the doc cannot be read or says nothing."""
    try:
        snap = _doc(AGENCY_DOC).get()
        doc = (snap.to_dict() or {}) if getattr(snap, "exists", True) else {}
        if agency_org and isinstance(doc.get("orgs"), dict):
            doc = doc["orgs"].get(agency_org) or doc
        said = str(doc.get("identity_provider") or "").strip().lower()
        return provider_of(said) if said else provider_of(default)
    except Exception:  # noqa: BLE001 - an unreadable agency doc keeps what the caller had
        return provider_of(default)


def access_token(slug: str | None, *, agency_org: str | None = None, client: dict | None = None,
                 provider: str | None = None) -> tuple[str, str]:
    """(access token, identity provider). Contract signature (round 149):
    `slug` reads that client's own sign in (msads-refresh-<slug> or the
    connection's pinned version); no slug, or `agency_org`, reads the agency
    manager sign in. `client` (a flat client) skips the store read. A record
    that does not say its mode is refused by name (resolve_identity's rule),
    never read as client mode."""
    if slug and agency_org is None:
        if client is None:
            from . import store
            doc = store.get(slug) or {}
            block = doc.get("msads") or {}
            client = {"client_slug": slug, "msads_mode": block.get("mode") or "", "org_id": doc.get("org_id") or "",
                      "msads_secret_ref": block.get("secret_ref") or "", "msads_account_id": block.get("account_id") or "0",
                      "msads_identity_provider": provider or block.get("identity_provider") or "",
                      "msads_customer_id": block.get("customer_id") or "",
                      "msads_manager_customer_id": block.get("manager_customer_id") or ""}
        ident = identity(dict(client, msads_account_id=client.get("msads_account_id") or "0"))
        if provider:
            ident.provider = provider_of(provider)
        return token_for(ident), ident.provider
    if agency_org and "/" in str(agency_org):
        return _connection_token(str(agency_org), provider)
    ref = agency_secret_name(agency_org)
    prov = provider_of(provider) if provider else _agency_provider(agency_org)
    ident = Identity(ref, ref, prov, "", "", "", "mcc", owner_of(ref))
    return token_for(ident), prov


def _connection_token(org_conn: str, provider: str | None = None) -> tuple[str, str]:
    """Round 149 (lead merge): an agency's own Microsoft Ads connection,
    named "<oid>/<cid>" by the portal. Its refresh token is the connection's
    pinned secret (conn-msads-<cid>/versions/N) recorded on
    orgs/<oid>/connections/<cid>, never September's agency secret. When
    Microsoft rotates it and a write back is due, write_back stores the new
    version and moves this record forward in the same conditional update
    that stamps it (round 149 corrections, Sec S5: a reconnect in between is
    never overwritten); the portal then moves the clients reading through it."""
    oid, cid = org_conn.split("/", 1)
    owner = (("orgs", oid, "connections", cid), "")
    snap = _doc(owner[0]).get()
    doc = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    ref = str(doc.get("secret_ref") or "")
    if not ref.startswith(f"conn-msads-{cid}"):
        raise RuntimeError("This Microsoft Ads connection has no stored sign in. Sign in again on Connections.")
    prov = provider_of(provider or doc.get("identity_provider"))
    ident = Identity(f"conn:{oid}/{cid}:{ref}", ref, prov, "", "", "", "connection", owner)
    return token_for(ident), prov


def headers(token: str, provider: str, customer_id: str | None = None, account_id: str | None = None) -> dict:
    """The Microsoft REST header set. Customer Management takes neither
    CustomerId nor CustomerAccountId; Campaign Management and Reporting take
    both (CustomerAccountId must equal the body's AccountId)."""
    h = {"Authorization": f"Bearer {token}", "DeveloperToken": auth.get_secret(SECRET_DEV_TOKEN),
         "Content-Type": "application/json"}
    if customer_id:
        h["CustomerId"] = digits(customer_id)
    if account_id:
        h["CustomerAccountId"] = digits(account_id)
    if provider == "google":
        h["IdentityProvider"] = "Google"
    return h


# ------------------------------------------------------------------ calls

def _sleep(seconds: float) -> None:   # injectable for tests
    time.sleep(seconds)


# ------------------------------------------------------------------ interactive mode
# Round 149 corrections (Sec S1). The pipeline waits out Microsoft's limits as
# documented (117: 60 seconds, 4204: fifteen minutes, 5xx: backing off from
# 30 seconds). A portal page cannot: a person is waiting and Cloud Run ends
# the request part way through its writes. Inside `with interactive():` every
# call here makes at most one quick retry, never sleeps a rate limit out,
# and the whole block shares one time budget; a throttled call raises
# MsadsError(BUSY_TEXT, kind="rate"). The pipeline never enters it.

INTERACTIVE_BUDGET = 20.0         # seconds for everything one portal request asks of Microsoft
INTERACTIVE_RETRY_WAIT = 1.0      # the one quick retry after a 5xx
_DEADLINE: contextvars.ContextVar = contextvars.ContextVar("msads_interactive_deadline", default=None)
_clock = time.monotonic           # injectable for tests


@contextlib.contextmanager
def interactive(budget: float = INTERACTIVE_BUDGET):
    """The portal's mode (see above). Nested blocks keep the outer deadline
    when it is sooner, so one request never gets more than one budget."""
    deadline = _clock() + budget
    outer = _DEADLINE.get()
    if outer is not None:
        deadline = min(deadline, outer)
    tok = _DEADLINE.set(deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(tok)


def is_interactive() -> bool:
    return _DEADLINE.get() is not None


def _remaining() -> float | None:
    d = _DEADLINE.get()
    return None if d is None else d - _clock()


def _out_of_time() -> MsadsError:
    return MsadsError(f"Microsoft did not answer within {int(INTERACTIVE_BUDGET)} seconds. {BUSY_TEXT}",
                      kind="rate")


def _timeout(default: float) -> float:
    """The request timeout: the default, or what is left of the budget."""
    left = _remaining()
    if left is None:
        return default
    if left <= 0:
        raise _out_of_time()
    return max(1.0, min(default, left))


def call(url: str, body: dict, token: str, provider: str, customer_id: str | None = None,
         account_id: str | None = None, *, max_attempts: int = 5) -> dict:
    """One POST with Microsoft's retry rules: 117 waits 60 seconds and 4204
    fifteen minutes (documented), up to their attempts; 429 and 5xx back off
    from 30 seconds. In interactive mode: no rate wait (BUSY_TEXT at once),
    one quick retry, the shared budget. The answer must be a JSON object;
    anything else raises MsadsError, never an empty answer."""
    quick = is_interactive()
    if quick:
        max_attempts = min(max_attempts, 2)
    attempt, delay, rate_tries = 0, 30, {}
    while True:
        attempt += 1
        resp = requests.post(url, headers=headers(token, provider, customer_id, account_id), json=body,
                             timeout=_timeout(120), allow_redirects=False)
        tracking = str((getattr(resp, "headers", None) or {}).get("TrackingId") or "")
        text = getattr(resp, "text", "") or ""
        if resp.status_code < 400:
            try:
                data = json.loads(text) if text else None
            except ValueError:
                data = None
            if not isinstance(data, dict):
                raise MsadsError("the answer could not be read as JSON", status=resp.status_code,
                                 tracking_id=tracking)
            return data
        err = classify(resp.status_code, text, tracking)
        if err.kind == "rate":
            if quick:
                raise MsadsError(BUSY_TEXT, code=err.code, error_code=err.error_code, status=err.status,
                                 tracking_id=tracking, kind="rate")
            name, wait, tries = RATE_CODES[err.code]
            rate_tries[err.code] = rate_tries.get(err.code, 0) + 1
            if rate_tries[err.code] < tries:
                _sleep(wait)
                continue
            raise err
        if resp.status_code in RETRYABLE_HTTP and err.kind != "auth" and attempt < max_attempts:
            wait = INTERACTIVE_RETRY_WAIT if quick else min(delay, 960)
            left = _remaining()
            if left is not None and left <= wait + 1:
                raise _out_of_time()
            _sleep(wait)
            delay *= 2
            continue
        if quick and resp.status_code == 429:
            raise MsadsError(BUSY_TEXT, status=429, tracking_id=tracking, kind="rate")
        raise err


# ------------------------------------------------------------------ Customer Management

def get_user(token: str, provider: str) -> dict:
    """GetUser with no UserId: the signed in user, the customers (manager
    accounts) they hold roles on and the ad accounts each role reaches.
      https://learn.microsoft.com/en-us/advertising/customer-management-service/getuser?view=bingads-13"""
    data = call(CUSTOMER_URL + "/User/Query", {"UserId": None}, token, provider)
    user = data.get("User") if isinstance(data.get("User"), dict) else None
    if user is None:
        raise MsadsError("GetUser returned no User")
    roles = []
    for r in data.get("CustomerRoles") or []:
        if not isinstance(r, dict):
            continue
        roles.append({"customer_id": digits(r.get("CustomerId")), "role_id": str(r.get("RoleId") or ""),
                      "account_ids": [digits(a) for a in r.get("AccountIds") or [] if digits(a)],
                      "linked_account_ids": [digits(a) for a in r.get("LinkedAccountIds") or [] if digits(a)]})
    name = user.get("Name") or {}
    return {"id": digits(user.get("Id")), "user_name": str(user.get("UserName") or ""),
            "email": str((user.get("ContactInfo") or {}).get("Email") or ""),
            "name": " ".join(x for x in (name.get("FirstName"), name.get("LastName")) if x),
            "customer_id": digits(user.get("CustomerId")), "customer_roles": roles,
            "account_ids": sorted({a for r in roles for a in r["account_ids"] + r["linked_account_ids"]})}


def get_account(token: str, provider: str, account_id: str) -> dict:
    """GetAccount: the settings the pipeline and the connect flow need.
      https://learn.microsoft.com/en-us/advertising/customer-management-service/getaccount?view=bingads-13"""
    data = call(CUSTOMER_URL + "/Account/Query", {"AccountId": digits(account_id), "ReturnAdditionalFields": None},
                token, provider)
    a = data.get("Account")
    if not isinstance(a, dict) or not digits(a.get("Id")):
        raise MsadsError("GetAccount returned no Account")
    return _account_row(a)


def _account_row(a: dict, customer_id: str = "") -> dict:
    # Round 150: LinkedAgencies (AdvertiserAccount, a CustomerInfo array: the
    # agency customers that manage this account on its owner's behalf) is
    # what tells a client account managed by a manager from the manager's own
    # account. Kept as ids; names come from GetCustomersInfo.
    #   https://learn.microsoft.com/en-us/advertising/customer-management-service/advertiseraccount?view=bingads-13
    agencies = a.get("LinkedAgencies")
    if isinstance(agencies, dict):   # a SOAP style wrapper ({"CustomerInfo": [...]}) read the same way
        agencies = agencies.get("CustomerInfo")
    linked = [digits((x or {}).get("Id")) for x in (agencies or []) if isinstance(x, dict) and digits(x.get("Id"))]
    return {"id": digits(a.get("Id")), "number": str(a.get("Number") or ""), "name": str(a.get("Name") or "")[:200],
            "customer_id": digits(a.get("ParentCustomerId")) or customer_id,
            "currency": str(a.get("CurrencyCode") or ""), "time_zone": str(a.get("TimeZone") or ""),
            "status": str(a.get("AccountLifeCycleStatus") or ""), "pause_reason": str(a.get("PauseReason") or ""),
            "linked_agencies": linked}


CUSTOMERS_TOP = 100


def customers_info(token: str, provider: str, top: int = CUSTOMERS_TOP) -> list[dict]:
    """GetCustomersInfo (round 150): the id and name of every customer the
    signed in user can reach, in Microsoft's order, once each. GetUser gives
    only customer ids; this is where their names come from.
      POST https://clientcenter.api.bingads.microsoft.com/CustomerManagement/v13/CustomersInfo/Query
      body {"CustomerNameFilter": "", "TopN": n}, answer {"CustomersInfo": [{"Id": long, "Name": string}]}
      https://learn.microsoft.com/en-us/advertising/customer-management-service/getcustomersinfo?view=bingads-13"""
    data = call(CUSTOMER_URL + "/CustomersInfo/Query", {"CustomerNameFilter": "", "TopN": max(1, int(top))},
                token, provider)
    raw = data.get("CustomersInfo")
    if isinstance(raw, dict):
        raw = raw.get("CustomerInfo")
    if raw is not None and not isinstance(raw, list):
        raise MsadsError("GetCustomersInfo returned an unreadable CustomersInfo")
    out, seen = [], set()
    for c in raw or []:
        if not isinstance(c, dict):
            continue
        cid = digits(c.get("Id"))
        if cid and cid not in seen:
            seen.add(cid)
            out.append({"id": cid, "name": str(c.get("Name") or "")[:90]})
    return out


LINKED_DETAIL_CAP = 200


class Linked(list):
    """linked_accounts' answer: the accounts (a list, as the contract says),
    plus `unread`, the ids whose details could not be read (left out), and
    `error`, the sentence a page shows for them ("" when none)."""
    unread: list
    error: str = ""
    customers: list = []


def unread_text(n: int) -> str:
    return "" if n <= 0 else ("1 account could not be read" if n == 1 else f"{n} accounts could not be read")


def linked_accounts(token: str, provider: str, manager_customer_id: str) -> list[dict]:
    """Every ad account under a manager (its own and linked ones), with the
    details GetAccount adds (currency, time zone, owning customer) for up to
    LINKED_DETAIL_CAP accounts; past the cap those fields are "" and
    details is False, never guessed.

    Round 149 corrections (Sec S2): one account whose details cannot be read
    is left out and counted (Linked.unread, Linked.error), and the rest are
    returned; a manager is never hidden because of one account. Only when
    every detail read failed is the first failure raised (an unreachable
    Microsoft, or a sign in that stopped working, is never an empty manager).
    In interactive mode the accounts the time budget does not reach are
    counted the same way.
      https://learn.microsoft.com/en-us/advertising/customer-management-service/getlinkedaccountsandcustomersinfo?view=bingads-13"""
    data = call(CUSTOMER_URL + "/LinkedAccountsAndCustomersInfo/Query",
                {"CustomerId": digits(manager_customer_id), "OnlyParentAccounts": False}, token, provider)
    if not isinstance(data.get("AccountsInfo"), list) and "AccountsInfo" in data and data["AccountsInfo"] is not None:
        raise MsadsError("GetLinkedAccountsAndCustomersInfo returned an unreadable AccountsInfo")
    out = Linked()
    out.unread, failures, tried = [], [], 0
    # Round 150: the customers the hierarchy names (linked customers under
    # this one), kept so the page can tell a customer that manages others.
    out.customers = [{"id": digits(c.get("Id")), "name": str(c.get("Name") or "")[:90]}
                     for c in (data.get("CustomersInfo") or []) if isinstance(c, dict) and digits(c.get("Id"))] \
        if isinstance(data.get("CustomersInfo"), list) else []
    for i, a in enumerate(data.get("AccountsInfo") or []):
        if not isinstance(a, dict) or not digits(a.get("Id")):
            continue
        row = _account_row(a)
        row["details"] = False
        if i < LINKED_DETAIL_CAP:
            left = _remaining()
            if left is not None and left <= 1:
                out.unread.append(row["id"])     # the budget ran out: counted, never guessed
                continue
            tried += 1
            try:
                got = get_account(token, provider, row["id"])
            except Exception as e:  # noqa: BLE001 - this account only
                failures.append(e)
                out.unread.append(row["id"])
                continue
            row.update({k: got[k] or row[k] for k in ("number", "name", "customer_id", "currency", "time_zone",
                                                      "status", "pause_reason")})
            row["linked_agencies"] = list(got.get("linked_agencies") or [])
            row["details"] = True
        out.append(row)
    if tried and len(failures) == tried:
        raise failures[0]
    out.error = unread_text(len(out.unread))
    return out


# ------------------------------------------------------------------ Campaign Management

# Round 173 (Remote CoWorker, Oct 8: "error 100 NullRequest ... The request
# message is null" on this call and the goals call): REST takes a flags value
# comma separated (Microsoft's SOAP to REST guide: "use array or comma
# separated format instead of space separated"). A space separated value
# fails to parse, and Microsoft then reads the whole body as null.
CAMPAIGN_TYPES = "Search,Shopping,Audience,Hotel,PerformanceMax,App"  # DynamicSearchAds is retired (now ad groups of Search)


def campaigns(token: str, provider: str, customer_id: str, account_id: str) -> list[dict]:
    """GetCampaignsByAccountId for every campaign type (the bidding scheme is
    not a campaign report column, so the pipeline joins it from here).
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getcampaignsbyaccountid?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/Campaigns/QueryByAccountId",
                {"AccountId": digits(account_id), "CampaignType": CAMPAIGN_TYPES, "ReturnAdditionalFields": None},
                token, provider, customer_id, account_id)
    if data.get("Campaigns") is not None and not isinstance(data.get("Campaigns"), list):
        raise MsadsError("GetCampaignsByAccountId returned an unreadable Campaigns list")
    out = []
    for c in data.get("Campaigns") or []:
        if not isinstance(c, dict) or not digits(c.get("Id")):
            continue
        scheme = c.get("BiddingScheme") if isinstance(c.get("BiddingScheme"), dict) else {}
        out.append({"id": digits(c.get("Id")), "name": str(c.get("Name") or ""), "status": str(c.get("Status") or ""),
                    "type": str(c.get("CampaignType") or ""), "bidding_scheme": str(scheme.get("Type") or ""),
                    "daily_budget": c.get("DailyBudget"),
                    # Round 179: a campaign on a shared budget names it here.
                    "budget_id": digits(c.get("BudgetId")),
                    # Round 193: the campaign's audience ads bid adjustment
                    # (None when Microsoft gives none: its default applies).
                    "audience_adjust": _num(c.get("AudienceAdsBidAdjustment")),
                    # Round 231 (M2c): the Manage page's budget and bidding
                    # detail. Money here is the account's currency units, not
                    # micros: Microsoft documents DailyBudget, TargetCpa and
                    # MaxCpc.Amount as amounts in the account's currency (this
                    # module's rule above, "never micros"), and the audit
                    # already compares DailyBudget with the warehouse's spend
                    # in currency units (ads_reads.ms_apply_live). TargetRoas
                    # is a percent (200 is 200%), unproven until a live read.
                    "budget_type": str(c.get("BudgetType") or ""),
                    "target_cpa": _num(scheme.get("TargetCpa")),
                    "target_roas": _num(scheme.get("TargetRoas")),
                    "max_cpc": _num(scheme["MaxCpc"].get("Amount")) if isinstance(scheme.get("MaxCpc"), dict)
                    else None})
    return out


def campaign_goal_ids(token: str, provider: str, customer_id: str, account_id: str) -> list[dict]:
    """Round 225 (review R224-6): each campaign's own conversion goals.
    Microsoft lets a campaign bid on goals of its own instead of the
    account's ("campaign level conversions"); such a campaign is never judged
    on the account's goals. The same call as campaigns(), asking for the
    GoalIds element ("A list of goal IDs") through the CampaignConversionGoal
    additional field. Its own read, so a failure here never fails the
    campaign settings read. Read only.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/campaign?view=bingads-13
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/campaignadditionalfield?view=bingads-13
    Returns [{"id", "goal_ids"}]: goal_ids is a list of digit strings ([]
    when GoalIds is null or empty: no campaign goals), or None when the
    answer has no GoalIds at all (unread). An unreadable GoalIds raises."""
    data = call(CAMPAIGN_URL + "/Campaigns/QueryByAccountId",
                {"AccountId": digits(account_id), "CampaignType": CAMPAIGN_TYPES,
                 "ReturnAdditionalFields": "CampaignConversionGoal"},
                token, provider, customer_id, account_id)
    if data.get("Campaigns") is not None and not isinstance(data.get("Campaigns"), list):
        raise MsadsError("GetCampaignsByAccountId returned an unreadable Campaigns list")
    out = []
    for c in data.get("Campaigns") or []:
        if not isinstance(c, dict) or not digits(c.get("Id")):
            continue
        if "GoalIds" not in c:
            goal_ids = None
        else:
            got = c.get("GoalIds")
            if got is None:
                got = []
            if not isinstance(got, list):
                raise MsadsError("GetCampaignsByAccountId returned an unreadable GoalIds list")
            goal_ids = []
            for g in got:
                if isinstance(g, bool) or not isinstance(g, (int, str)) or not str(g).strip().isdigit():
                    raise MsadsError("GetCampaignsByAccountId returned an unreadable goal id")
                goal_ids.append(str(g).strip())
        out.append({"id": digits(c.get("Id")), "goal_ids": goal_ids})
    return out


def _num(v):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def budget_opportunities(token: str, provider: str, customer_id: str, account_id: str) -> list[dict]:
    """Round 179: GetBudgetOpportunities with no campaign: Microsoft's
    suggested daily budget for each campaign it sees room for (paused ones
    are left out), with weekly click, cost and impression estimates per
    budget point. Read only; a suggestion is never applied from here.
      https://learn.microsoft.com/en-us/advertising/ad-insight-service/getbudgetopportunities?view=bingads-13"""
    data = call(ADINSIGHT_URL + "/BudgetOpportunities/Query", {"CampaignId": None},
                token, provider, customer_id, account_id)
    got = data.get("Opportunities")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetBudgetOpportunities returned an unreadable Opportunities list")
    out = []
    for o in got or []:
        if not isinstance(o, dict) or not digits(o.get("CampaignId")):
            continue
        points = []
        for p in o.get("BudgetPoints") or []:
            if isinstance(p, dict) and _num(p.get("BudgetAmount")) is not None:
                points.append({"budget": _num(p.get("BudgetAmount")), "type": str(p.get("BudgetPointType") or ""),
                               "weekly_clicks": _num(p.get("EstimatedWeeklyClicks")),
                               "weekly_cost": _num(p.get("EstimatedWeeklyCost")),
                               "weekly_impressions": _num(p.get("EstimatedWeeklyImpressions"))})
        out.append({"campaign_id": digits(o.get("CampaignId")), "current": _num(o.get("CurrentBudget")),
                    "recommended": _num(o.get("RecommendedBudget")), "budget_type": str(o.get("BudgetType") or ""),
                    "more_clicks": _num(o.get("IncreaseInClicks")),
                    "more_impressions": _num(o.get("IncreaseInImpressions")), "points": points})
    return out


# Round 287 (docket M2 slice 9): auction insights, read only.
#   https://learn.microsoft.com/en-us/advertising/ad-insight-service/getauctioninsightdata?view=bingads-13
#   https://learn.microsoft.com/en-us/advertising/ad-insight-service/auctioninsightkpi?view=bingads-13
# UNVERIFIED: the REST page shows the SearchParameters item with no "Type"
# discriminator, and the derived type's name in REST is not written down.
# The read tries the class name first, then the short name only after an
# HTTP 400, and keeps the first form Microsoft accepts for this process.
# Review R287-T1: no form without a Type (Microsoft could take it as the
# base type and ignore the dates); a 400 on both forms shows the first
# answer. The round doc asks for the form seen on the first live read.
AUCTION_ENTITY_LIMIT = 200
AUCTION_DATE_TYPES = ("DateRangeSearchParameter", "DateRange")
_auction_date_type: list = []   # the form Microsoft accepted, once seen
_auction_lock = threading.Lock()
AUCTION_KPIS = ("ImpressionShare", "OverlapRate", "AboveRate", "TopOfPageRate", "AbsoluteTopOfPageRate",
                "OutrankingShare")


def auction_insights(token: str, provider: str, customer_id: str, account_id: str, entity_type: str,
                     entity_ids: list[str], start: dt.date, end: dt.date) -> dict:
    """GetAuctionInsightData for one entity type and up to 200 ids over one
    date range, no segments, read only. {"rows": [{"domain", <kpis>}],
    "used_impressions", "used_keywords", "date_type"}. Values are as
    Microsoft gives them (the page does not say whether a rate is 0 to 1 or
    0 to 100). AveragePosition is left out: Microsoft has sent 0 since
    March 2021."""
    if entity_type not in ("Account", "Campaign", "AdGroup", "Keyword"):
        raise ValueError("unknown entity type")
    ids = [digits(i) for i in entity_ids or [] if digits(i)]
    if entity_type != "Account" and not ids:
        raise ValueError("auction insights need at least one id")
    if len(ids) > AUCTION_ENTITY_LIMIT:
        raise ValueError(f"auction insights take at most {AUCTION_ENTITY_LIMIT} ids")
    if end < start:
        raise ValueError("the date range ends before it starts")
    forms = list(_auction_date_type[:1]) or list(AUCTION_DATE_TYPES)
    first = None
    for i, form in enumerate(forms):
        param = {"Type": form, "StartDate": _ymd(start), "EndDate": _ymd(end)}
        body = {"EntityType": entity_type, "EntityIds": ids or None, "SearchParameters": [param],
                "ReturnAdditionalFields": "AbsoluteTopOfPageRate"}
        try:
            data = call(ADINSIGHT_URL + "/AuctionInsightData/Query", body, token, provider, customer_id, account_id)
        except MsadsError as e:
            if e.status == 400 and not _auction_date_type and i < len(forms) - 1:
                first = e
                continue
            if first is not None and e.status == 400:
                raise first from e
            raise
        with _auction_lock:   # review R287-T2: one form, learned once
            if not _auction_date_type:
                _auction_date_type.append(form)
                _LOG.info("msads auction insights date range form: %s", form)
        break
    else:  # pragma: no cover - the loop raises or breaks
        raise first or MsadsError("GetAuctionInsightData was not asked")
    res = data.get("Result")
    if res is None:
        return {"rows": [], "used_impressions": None, "used_keywords": None, "date_type": form}
    if not isinstance(res, dict):
        raise MsadsError("GetAuctionInsightData returned an unreadable Result")
    entries = res.get("Entries")
    if entries is not None and not isinstance(entries, list):
        raise MsadsError("GetAuctionInsightData returned an unreadable Entries list")
    rows = []
    for en in entries or []:
        if not isinstance(en, dict):
            continue
        kpi = en.get("AggregatedKpi") if isinstance(en.get("AggregatedKpi"), dict) else {}
        row = {"domain": str(en.get("DisplayDomain") or "")[:200]}
        for k in AUCTION_KPIS:
            row[k] = _num(kpi.get(k))
        rows.append(row)
    rows.sort(key=lambda r: (-(r["ImpressionShare"] or 0), r["domain"]))
    return {"rows": rows, "used_impressions": _num(res.get("UsedImpressions")),
            "used_keywords": _num(res.get("UsedKeywords")), "date_type": form}


def auto_tagging(token: str, provider: str, customer_id: str, account_id: str) -> bool | None:
    """Round 188: GetAccountProperties for MSCLKIDAutoTaggingEnabled, read
    only. True or False as Microsoft says ("true" or "false"); None when the
    answer does not carry it. A partial error fails the read.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getaccountproperties?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/AccountProperties/Query", {"AccountPropertyNames": ["MSCLKIDAutoTaggingEnabled"]},
                token, provider, customer_id, account_id)
    partial = [e for e in data.get("PartialErrors") or [] if isinstance(e, dict)]
    if partial:
        e = partial[0]
        raise MsadsError(str(e.get("Message") or "partial error")[:300], code=_code(e),
                         error_code=str(e.get("ErrorCode") or ""))
    got = data.get("AccountProperties")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetAccountProperties returned an unreadable AccountProperties list")
    for p in got or []:
        if isinstance(p, dict) and str(p.get("Name") or "") == "MSCLKIDAutoTaggingEnabled":
            return flag(p.get("Value"))
    return None


def campaign_criterions(token: str, provider: str, customer_id: str, account_id: str, campaign_id: str,
                        criterion_type: str) -> list[dict]:
    """Round 186b (round 187): GetCampaignCriterionsByIds for one campaign and
    one criterion type (Microsoft takes one of each per call), read only.
    Each item: the inner criterion's type, whether it excludes (the outer
    NegativeCampaignCriterion), and a location intent's IntentOption. A
    partial error or an item Microsoft could not return fails the read: the
    audit judges a campaign's locations only when it has all of them.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getcampaigncriterionsbyids?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/CampaignCriterions/QueryByIds",
                {"CampaignCriterionIds": None, "CampaignId": digits(campaign_id), "CriterionType": criterion_type,
                 "ReturnAdditionalFields": None},
                token, provider, customer_id, account_id)
    got = data.get("CampaignCriterions")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetCampaignCriterionsByIds returned an unreadable CampaignCriterions list")
    partial = [e for e in data.get("PartialErrors") or [] if isinstance(e, dict)]
    if partial:
        e = partial[0]
        raise MsadsError(str(e.get("Message") or "partial error")[:300], code=_code(e),
                         error_code=str(e.get("ErrorCode") or ""))
    out = []
    for c in got or []:
        if not isinstance(c, dict):
            raise MsadsError("GetCampaignCriterionsByIds left out a criterion")
        inner = c.get("Criterion") if isinstance(c.get("Criterion"), dict) else {}
        # Round 286 (M2 slice 8, part 0): also the criterion's id, its outer
        # type, a device's name and operating system, a location's id and
        # the bid, exactly as Microsoft gives them, so the device shape is
        # seen on a live read before any write is built.
        bid = c.get("CriterionBid") if isinstance(c.get("CriterionBid"), dict) else {}
        mult = bid.get("Multiplier")
        try:
            mult = None if mult is None or mult == "" else float(mult)
        except (TypeError, ValueError):
            mult = None
        out.append({"type": str(inner.get("Type") or ""), "status": str(c.get("Status") or ""),
                    "negative": str(c.get("Type") or "") == "NegativeCampaignCriterion",
                    "intent": str(inner.get("IntentOption") or ""),
                    "id": digits(c.get("Id")), "outer_type": str(c.get("Type") or "")[:80],
                    "device": str(inner.get("DeviceName") or "")[:80], "os": str(inner.get("OSName") or "")[:80],
                    "location_id": digits(inner.get("LocationId")), "bid_type": str(bid.get("Type") or "")[:80],
                    "multiplier": mult})
    return out


def ad_groups(token: str, provider: str, customer_id: str, account_id: str, campaign_id: str) -> list[dict]:
    """Round 193: GetAdGroupsByCampaignId for one campaign, read only. Each
    ad group's status, its Network (OwnedAndOperatedAndSyndicatedSearch puts
    it on syndicated search partners, OwnedAndOperatedOnly keeps it on
    Microsoft's own sites) and its AudienceAdsBidAdjustment (minus 100 keeps
    audience ads off; None inherits the campaign's). A partial error or an
    item Microsoft could not return fails the read: a campaign is judged on
    all its ad groups or not at all.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getadgroupsbycampaignid?view=bingads-13
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/adgroup?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/AdGroups/QueryByCampaignId",
                {"CampaignId": digits(campaign_id), "ReturnAdditionalFields": None},
                token, provider, customer_id, account_id)
    got = data.get("AdGroups")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetAdGroupsByCampaignId returned an unreadable AdGroups list")
    partial = [e for e in data.get("PartialErrors") or [] if isinstance(e, dict)]
    if partial:
        e = partial[0]
        raise MsadsError(str(e.get("Message") or "partial error")[:300], code=_code(e),
                         error_code=str(e.get("ErrorCode") or ""))
    out = []
    for g in got or []:
        if not isinstance(g, dict) or not digits(g.get("Id")):
            raise MsadsError("GetAdGroupsByCampaignId left out an ad group")
        # Round 208 (review of the Codex fix): an older "draft" status is read
        # as not active rather than failing the whole read.
        if str(g.get("Status") or "").lower() not in ("active", "paused", "expired", "deleted", "draft"):
            raise MsadsError("GetAdGroupsByCampaignId returned an unreadable ad group status")
        out.append({"id": digits(g.get("Id")), "status": str(g.get("Status") or ""),
                    "network": str(g.get("Network") or ""),
                    "audience_adjust": _num(g.get("AudienceAdsBidAdjustment"))})
    return out


def _partial(data: dict) -> None:
    partial = [e for e in data.get("PartialErrors") or [] if isinstance(e, dict)]
    if partial:
        e = partial[0]
        raise MsadsError(str(e.get("Message") or "partial error")[:300], code=_code(e),
                         error_code=str(e.get("ErrorCode") or ""))


def negative_lists(token: str, provider: str, customer_id: str, account_id: str,
                   names: dict | None = None) -> dict:
    """Round 195: GetSharedEntities for the account's negative keyword lists,
    read only: {list id: item count} (None when Microsoft gives no count).
    Round 231: `names`, when given, is filled with {list id: name}.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getsharedentities?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/SharedEntities/Query",
                {"SharedEntityType": "NegativeKeywordList", "SharedEntityScope": "Account"},
                token, provider, customer_id, account_id)
    got = data.get("SharedEntities")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetSharedEntities returned an unreadable SharedEntities list")
    out = {}
    for e in got or []:
        if not isinstance(e, dict) or not digits(e.get("Id")):
            raise MsadsError("GetSharedEntities left out a list")
        n = _num(e.get("ItemCount"))
        out[digits(e.get("Id"))] = None if n is None else int(n)
        if names is not None:
            names[digits(e.get("Id"))] = str(e.get("Name") or "")
    return out


def list_associations(token: str, provider: str, customer_id: str, account_id: str,
                      campaign_ids: list[str], known: dict | None = None) -> dict:
    """Round 195: GetSharedEntityAssociationsByEntityIds for up to 100
    campaigns: {campaign id: [list id]} of the negative keyword lists
    attached to each, read only. A partial error fails it. Review: Microsoft
    answers null where an association was not retrieved, so when a batch has
    a null, every campaign in that batch is None: the missing association
    could be another list for a campaign that already has one.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getsharedentityassociationsbyentityids?view=bingads-13"""
    out = {digits(c): [] for c in campaign_ids}
    for i in range(0, len(campaign_ids), 100):
        data = call(CAMPAIGN_URL + "/SharedEntityAssociations/QueryByEntityIds",
                    {"EntityIds": [digits(c) for c in campaign_ids[i:i + 100]], "EntityType": "Campaign",
                     "SharedEntityType": "NegativeKeywordList", "SharedEntityScope": "Account",
                     "ReturnAdditionalFields": None},
                    token, provider, customer_id, account_id)
        _partial(data)
        got = data.get("Associations")
        if got is not None and not isinstance(got, list):
            raise MsadsError("GetSharedEntityAssociationsByEntityIds returned an unreadable Associations list")
        batch = [digits(c) for c in campaign_ids[i:i + 100]]
        nulls = False
        for a in got or []:
            if a is None:
                nulls = True   # Microsoft's null: an association not retrieved
                continue
            if not isinstance(a, dict):
                raise MsadsError("GetSharedEntityAssociationsByEntityIds returned an unreadable association")
            cid = digits(a.get("EntityId"))
            sid = digits(a.get("SharedEntityId"))
            if not cid or not sid:
                raise MsadsError("GetSharedEntityAssociationsByEntityIds returned an incomplete association")
            if cid in batch and isinstance(out.get(cid), list) and sid and sid not in out[cid] \
                    and str(a.get("Status") or "Active").lower() != "deleted":
                out[cid].append(sid)
        if nulls:
            for cid in batch:
                # Round 208: a caller that only asks whether a campaign has
                # any list may keep the lists that did come back (`known`);
                # the full answer stays unknown for the whole batch.
                if known is not None and out.get(cid):
                    known[cid] = list(out[cid])
                out[cid] = None
    return out


def account_list_associations(token: str, provider: str, customer_id: str, account_id: str) -> list[str] | None:
    """Round 214: the negative keyword lists attached to the account itself
    (account level negative keywords, which apply to every campaign), read
    only: [list id], or None when Microsoft answers null for an association
    (not retrieved). A partial error fails it. Unproven until the first live
    read answers.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getsharedentityassociationsbyentityids?view=bingads-13"""
    acct = digits(account_id)
    if not acct:
        raise MsadsError("no account id to read its negative keyword lists")
    data = call(CAMPAIGN_URL + "/SharedEntityAssociations/QueryByEntityIds",
                {"EntityIds": [acct], "EntityType": "Account", "SharedEntityType": "NegativeKeywordList",
                 "SharedEntityScope": "Account", "ReturnAdditionalFields": None},
                token, provider, customer_id, account_id)
    _partial(data)
    got = data.get("Associations")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetSharedEntityAssociationsByEntityIds returned an unreadable Associations list")
    out = []
    for a in got or []:
        if a is None:
            return None   # Microsoft's null: an association not retrieved
        if not isinstance(a, dict) or not digits(a.get("SharedEntityId")):
            raise MsadsError("GetSharedEntityAssociationsByEntityIds returned an incomplete association")
        if digits(a.get("EntityId")) not in ("", acct):
            raise MsadsError("GetSharedEntityAssociationsByEntityIds answered for another account")
        sid = digits(a.get("SharedEntityId"))
        if sid not in out and str(a.get("Status") or "Active").lower() != "deleted":
            out.append(sid)
    return out


def _negative_items(items, what: str) -> list[dict]:
    """Negative keywords as [{"text", "match"}]: the text trimmed, the match
    type lower case (Microsoft's negatives are exact or phrase). Incomplete
    items fail the read rather than guessing their text or matching rule."""
    if items is not None and not isinstance(items, list):
        raise MsadsError(f"{what} returned unreadable negative keywords")
    out = []
    for k in items or []:
        if not isinstance(k, dict):
            raise MsadsError(f"{what} returned an unreadable negative keyword")
        text = " ".join(k["Text"].split()) if isinstance(k.get("Text"), str) else ""
        match = str(k.get("MatchType") or "").strip().lower()
        if not text or match not in ("exact", "phrase"):
            raise MsadsError(f"{what} returned an incomplete negative keyword")
        out.append({"text": text, "match": match})
    return out


def entity_negative_keywords(token: str, provider: str, customer_id: str, account_id: str, entity_id: str,
                             entity_type: str, parent_id: str | None = None) -> list[dict] | None:
    """Round 202 (docket M1, search terms and S07): the negative keywords one
    campaign or ad group holds itself, as [{"text", "match"}], read only.
    Microsoft takes one entity per call. A partial error fails it; a null
    item (Microsoft: not retrieved) is None, unknown, never an empty list.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getnegativekeywordsbyentityids?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/NegativeKeywords/QueryByEntityIds",
                {"EntityIds": [digits(entity_id)], "EntityType": entity_type,
                 "ParentEntityId": digits(parent_id) if parent_id else digits(account_id)},
                token, provider, customer_id, account_id)
    _partial(data)
    got = data.get("EntityNegativeKeywords")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetNegativeKeywordsByEntityIds returned an unreadable list")
    out = []
    for e in got or []:
        if e is None:
            return None   # Microsoft's null: not retrieved, so unknown
        if not isinstance(e, dict):
            raise MsadsError("GetNegativeKeywordsByEntityIds returned an unreadable item")
        if digits(e.get("EntityId")) != digits(entity_id):
            raise MsadsError("GetNegativeKeywordsByEntityIds returned a different or missing entity")
        out += _negative_items(e.get("NegativeKeywords"), "GetNegativeKeywordsByEntityIds")
    return out


def entity_negatives(token: str, provider: str, customer_id: str, account_id: str, entity_id: str,
                     entity_type: str, parent_id: str | None = None) -> int | None:
    """Round 195: how many negative keywords one campaign or ad group holds
    itself (lists are read apart); None when Microsoft did not retrieve it.
    Round 202: counted from entity_negative_keywords, one reading of the
    answer for both."""
    got = entity_negative_keywords(token, provider, customer_id, account_id, entity_id, entity_type, parent_id)
    return None if got is None else len(got)


def list_negative_keywords(token: str, provider: str, customer_id: str, account_id: str,
                           list_id: str) -> list[dict]:
    """Round 202: the items of one account negative keyword list, as
    [{"text", "match"}], read only (GetListItemsBySharedList). Any item that
    is not a negative keyword, or an unreadable answer, fails the read.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getlistitemsbysharedlist?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/ListItems/QueryBySharedList",
                {"SharedList": {"Id": digits(list_id), "Type": "NegativeKeywordList"},
                 "SharedEntityScope": "Account"},
                token, provider, customer_id, account_id)
    got = data.get("ListItems")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetListItemsBySharedList returned an unreadable ListItems list")
    for k in got or []:
        if isinstance(k, dict) and str(k.get("Type") or "NegativeKeyword") != "NegativeKeyword":
            raise MsadsError("GetListItemsBySharedList returned an item that is not a negative keyword")
    return _negative_items(got, "GetListItemsBySharedList")


def _words(text: str) -> list[str]:
    """Words for matching: Unicode composed (NFC) and case folded; an
    apostrophe inside a word ("kid's") and a point between digits ("3.5")
    stay part of the word; every other mark separates words. An
    approximation of Microsoft's own normalising, which it does not publish
    in full."""
    import unicodedata
    t = unicodedata.normalize("NFC", str(text or "")).casefold()
    out = []
    for i, ch in enumerate(t):
        keep = ch.isalnum() or (ch in "'’" and 0 < i < len(t) - 1 and t[i - 1].isalnum() and t[i + 1].isalnum()) \
            or (ch == "." and 0 < i < len(t) - 1 and t[i - 1].isdigit() and t[i + 1].isdigit())
        out.append(("'" if ch == "’" else ch) if keep else " ")
    return "".join(out).split()


def blocked_by(term: str, negatives: list[dict]) -> dict | None:
    """Round 202: the first negative that keeps a search term from showing,
    under Microsoft's rules, or None. An exact negative blocks the query
    that is exactly its words; a phrase negative blocks any query holding its
    words in order, next to each other. Case and punctuation do not count.
    Microsoft has no broad negative; unreadable matching rules raise an
    error rather than inventing phrase matching. Negatives do not stretch
    to close variants (a plural is a different word)."""
    q = _words(term)
    if not q:
        return None
    # Validate the complete set before accepting a match from any item.
    for n in negatives or []:
        if (not isinstance(n, dict) or not isinstance(n.get("text"), str) or not n["text"].strip()
                or str(n.get("match") or "").strip().lower() not in ("exact", "phrase")):
            raise MsadsError("The negative keyword set is incomplete")
    for n in negatives or []:
        w = _words(n.get("text"))
        if not w:
            continue
        if str(n.get("match") or "").strip().lower() == "exact":
            if q == w:
                return n
        elif any(q[i:i + len(w)] == w for i in range(len(q) - len(w) + 1)):
            return n
    return None


GOAL_TYPES = "Url,Duration,PagesViewedPerVisit,Event,AppInstall,OfflineConversion,InStoreTransaction"
# Round 272 (Oct 11, the September Enterprise read): Microsoft refuses the
# whole GetConversionGoalsByIds call with 5359
# InStoreTransactionPilotNotEnabledForCustomer when the request names
# InStoreTransaction for a customer outside that pilot, which is most
# customers. The read then asks once more without it, and this process
# remembers the (CustomerId header, account) pair for six hours so later
# reads ask without it from the start. Review R272-1: the header is the
# manager's id for a managed account, so the account is part of the key; one
# refused account never hides another account's in store goals. The six
# hours let a customer later enrolled in the pilot be asked again.
GOAL_TYPES_NO_IN_STORE = "Url,Duration,PagesViewedPerVisit,Event,AppInstall,OfflineConversion"
IN_STORE_PILOT_CODE, IN_STORE_PILOT_NAME = 5359, "InStoreTransactionPilotNotEnabledForCustomer"
IN_STORE_MEMORY_S = 6 * 3600
_NO_IN_STORE: dict = {}


def in_store_refused(e) -> bool:
    """True when one Microsoft answer (a MsadsError or a {Code, ErrorCode}
    item) is the in store pilot refusal, by its code or its name."""
    if isinstance(e, dict):
        return _code(e) == IN_STORE_PILOT_CODE or str(e.get("ErrorCode") or "") == IN_STORE_PILOT_NAME
    return getattr(e, "code", None) == IN_STORE_PILOT_CODE or str(getattr(e, "error_code", "") or "") == IN_STORE_PILOT_NAME


def _in_store_key(customer_id: str, account_id: str) -> tuple | None:
    acct = digits(account_id)
    return (digits(customer_id), acct) if acct else None   # no account, nothing remembered


def in_store_skipped(customer_id: str, account_id: str) -> bool:
    """True when this process saw Microsoft refuse the in store goal type for
    this account under this CustomerId in the last six hours, so its goal
    reads leave that type out."""
    import time
    key = _in_store_key(customer_id, account_id)
    at = _NO_IN_STORE.get(key) if key else None
    return at is not None and time.monotonic() - at < IN_STORE_MEMORY_S


def _remember_no_in_store(customer_id: str, account_id: str) -> None:
    import time
    key = _in_store_key(customer_id, account_id)
    if key:
        _NO_IN_STORE[key] = time.monotonic()


def conversion_goals(token: str, provider: str, customer_id: str, account_id: str, *,
                     strict: bool = False) -> list[dict]:
    """GetConversionGoalsByIds with no ids: every goal of every type the
    account can see (account and manager scoped). The value list for
    ConversionGoalTypes is comma separated: REST's spelling of a flags
    value (round 173; space separated is SOAP's and REST reads it as null).
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getconversiongoalsbyids?view=bingads-13"""
    def ask(types: str) -> dict:
        return call(CAMPAIGN_URL + "/ConversionGoals/QueryByIds",
                    {"ConversionGoalIds": None, "ConversionGoalTypes": types, "ReturnAdditionalFields": None},
                    token, provider, customer_id, account_id)
    # Round 272: a customer outside the in store pilot gets every other type
    # (5359 refuses the whole call); asked again once, never in a loop.
    if in_store_skipped(customer_id, account_id):
        data = ask(GOAL_TYPES_NO_IN_STORE)
    else:
        try:
            data = ask(GOAL_TYPES)
        except MsadsError as e:
            if not in_store_refused(e):
                raise
            _remember_no_in_store(customer_id, account_id)
            data = ask(GOAL_TYPES_NO_IN_STORE)
    goals = data.get("ConversionGoals")
    if goals is not None and not isinstance(goals, list):
        raise MsadsError("GetConversionGoalsByIds returned an unreadable ConversionGoals list")
    # The same refusal as a partial error says only that no in store goal
    # exists for this customer; every other partial error still counts.
    partial = [e for e in data.get("PartialErrors") or [] if isinstance(e, dict) and not in_store_refused(e)]
    # Round 186 review: the audit's live read (strict) needs the whole list,
    # so any partial error fails it; the collector keeps what came back.
    if partial and (strict or not goals):
        e = partial[0]
        raise MsadsError(str(e.get("Message") or "partial error")[:300], code=_code(e),
                         error_code=str(e.get("ErrorCode") or ""))
    if strict and any(not isinstance(g, dict) or not digits(g.get("Id")) for g in goals or []):
        raise MsadsError("GetConversionGoalsByIds left out a goal")
    return [g for g in goals or [] if isinstance(g, dict) and digits(g.get("Id"))]


def customer_lists(token: str, provider: str, customer_id: str, account_id: str) -> list[dict]:
    """Round 293 (docket M2 slice 11, part 2a): GetAudiencesByIds with no ids
    and Type CustomerList: the account's customer lists, read only. Each:
    id, name, membership days (-1 is no end), scope, and the sizes Microsoft
    gives (None when it gives none). A partial error or an item without an
    id fails the read: a person chooses from all of them or none.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getaudiencesbyids?view=bingads-13
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/customerlist?view=bingads-13"""
    data = call(CAMPAIGN_URL + "/Audiences/QueryByIds",
                {"AudienceIds": None, "Type": "CustomerList", "ReturnAdditionalFields": None},
                token, provider, customer_id, account_id)
    got = data.get("Audiences")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetAudiencesByIds returned an unreadable Audiences list")
    _partial(data)
    out = []
    for a in got or []:
        if not isinstance(a, dict) or not digits(a.get("Id")):
            raise MsadsError("GetAudiencesByIds left out a list")
        if str(a.get("Type") or "CustomerList") != "CustomerList":
            continue
        days = _num(a.get("MembershipDuration"))
        search = _num(a.get("SearchSize"))
        network = _num(a.get("AudienceNetworkSize"))
        out.append({"id": digits(a.get("Id")), "name": str(a.get("Name") or "")[:200],
                    "days": None if days is None else int(days), "scope": str(a.get("Scope") or "")[:40],
                    "search_size": None if search is None else int(search),
                    "network_size": None if network is None else int(network)})
    return out



def offline_conversion_reports(token: str, provider: str, customer_id: str, account_id: str,
                               start: dt.date, end: dt.date) -> list[dict]:
    """Round 296 (docket M2 slice 10, the confirmation read):
    GetOfflineConversionReports, read only: Microsoft's own daily count of
    the offline conversions the account took and refused, by the UTC day of
    the upload, from `start` to `end` (inclusive). Each: date (YYYY-MM-DD),
    received and refused (None when Microsoft gives no count). The day's
    file of rows (FileUrl) is never kept or fetched: it lists people.
      https://learn.microsoft.com/en-us/advertising/campaign-management-service/getofflineconversionreports?view=bingads-13"""
    if end < start:
        raise ValueError("the end is before the start")
    # Review R296-T1: the end is the next midnight, or now when that is
    # later than now, so the read never asks about the future.
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    stop = min(dt.datetime.combine(end + dt.timedelta(days=1), dt.time(0), dt.timezone.utc), now)
    body = {"StartDateUtc": f"{start.isoformat()}T00:00:00Z",
            "EndDateUtc": stop.strftime("%Y-%m-%dT%H:%M:%SZ")}
    data = call(CAMPAIGN_URL + "/OfflineConversionReports/Query", body, token, provider, customer_id, account_id)
    _partial(data)
    got = data.get("DailySummaries")
    if got is not None and not isinstance(got, list):
        raise MsadsError("GetOfflineConversionReports returned an unreadable DailySummaries list")
    def count(v):
        n = _num(v)
        return None if n is None or n < 0 or n != int(n) else int(n)

    def add(a, b):
        return b if a is None else a if b is None else a + b
    days = {}
    for d in got or []:
        if not isinstance(d, dict):
            raise MsadsError("GetOfflineConversionReports returned an unreadable day")
        # Review R296-T2: the whole value is read; a time with an offset
        # counts on its UTC day; a day given twice is added up.
        raw = str(d.get("UploadDate") or "").strip().replace("Z", "+00:00")
        try:
            when = dt.datetime.fromisoformat(raw) if "T" in raw else dt.datetime.combine(
                dt.date.fromisoformat(raw), dt.time(0), dt.timezone.utc)
        except ValueError:
            raise MsadsError("GetOfflineConversionReports returned a day without a date") from None
        if when.tzinfo is not None:
            when = when.astimezone(dt.timezone.utc)
        day = when.date().isoformat()
        row = days.setdefault(day, {"date": day, "received": None, "refused": None})
        row["received"] = add(row["received"], count(d.get("SuccessCount")))
        row["refused"] = add(row["refused"], count(d.get("FailureCount")))
    return sorted(days.values(), key=lambda r: r["date"], reverse=True)


# ------------------------------------------------------------------ Reporting

MAX_CAMPAIGNS_PER_REPORT = 300   # AccountThroughCampaignReportScope.Campaigns
#   https://learn.microsoft.com/en-us/advertising/reporting-service/accountthroughcampaignreportscope?view=bingads-13


def _ymd(d: dt.date) -> dict:
    return {"Day": d.day, "Month": d.month, "Year": d.year}


def report_request(report_type: str, columns: list[str], account_id: str, start: dt.date, end: dt.date,
                   time_zone: str = "", campaign_ids: list[str] | None = None, name: str = "") -> dict:
    """One ReportRequest (the JSON `Type` discriminator names the subtype).
    Header and footer are kept on purpose: "Rows: N" in the header and the
    copyright footer let the parser prove the file is whole. A campaign list
    of more than 300 must be split by the caller (split_campaigns)."""
    if campaign_ids and len(campaign_ids) > MAX_CAMPAIGNS_PER_REPORT:
        raise ValueError(f"a report scope holds at most {MAX_CAMPAIGNS_PER_REPORT} campaigns")
    scope = ({"AccountIds": None, "Campaigns": [{"AccountId": digits(account_id), "CampaignId": digits(c)}
                                                for c in campaign_ids]}
             if campaign_ids else {"AccountIds": [digits(account_id)]})
    time_ = {"CustomDateRangeStart": _ymd(start), "CustomDateRangeEnd": _ymd(end), "PredefinedTime": None}
    if time_zone:
        time_["ReportTimeZone"] = time_zone
    return {"ReportRequest": {
        "Type": report_type, "ExcludeColumnHeaders": False, "ExcludeReportFooter": False,
        "ExcludeReportHeader": False, "Format": "Csv", "FormatVersion": "2.0",
        "ReportName": name or report_type, "ReturnOnlyCompleteData": False,
        "Aggregation": "Daily", "Columns": list(columns), "Scope": scope, "Time": time_}}


def split_campaigns(campaign_ids: list[str]) -> list[list[str]]:
    ids = list(campaign_ids or [])
    return [ids[i:i + MAX_CAMPAIGNS_PER_REPORT] for i in range(0, len(ids), MAX_CAMPAIGNS_PER_REPORT)]


POLL_FIRST, POLL_MAX, POLL_TIMEOUT = 2.0, 30.0, 900.0


def submit(token: str, provider: str, customer_id: str, account_id: str, request: dict) -> str:
    data = call(SUBMIT_URL, request, token, provider, customer_id, account_id)
    rid = str(data.get("ReportRequestId") or "").strip()
    if not rid:
        raise MsadsError("SubmitGenerateReport returned no ReportRequestId")
    return rid


def poll(token: str, provider: str, customer_id: str, account_id: str, request_id: str,
         timeout: float = POLL_TIMEOUT) -> str | None:
    """Poll with backoff until Success (the download URL, or None when
    Microsoft says there is no data: "Even when the Status is set to Success,
    this element can be nil if no data is available") or Error.
      https://learn.microsoft.com/en-us/advertising/reporting-service/reportrequeststatus?view=bingads-13"""
    waited, delay = 0.0, POLL_FIRST
    while True:
        data = call(POLL_URL, {"ReportRequestId": request_id}, token, provider, customer_id, account_id)
        st = data.get("ReportRequestStatus")
        if not isinstance(st, dict):
            raise MsadsError("PollGenerateReport returned no ReportRequestStatus")
        status = str(st.get("Status") or "")
        if status == "Success":
            url = st.get("ReportDownloadUrl")
            return str(url) if url else None
        if status == "Error":
            raise MsadsError(f"the report request {request_id} ended in Error")
        if status != "Pending":
            raise MsadsError(f"the report request {request_id} has an unreadable status {status[:40]!r}")
        if waited >= timeout:
            raise MsadsError(f"the report request {request_id} was not ready after {int(waited)} seconds")
        _sleep(delay)
        waited += delay
        delay = min(delay * 1.5, POLL_MAX)


def download(url: str, timeout: float | None = None) -> str:
    """The report file: a zip holding one CSV. A body that is not a zip, or
    a zip with no CSV, is an error, never an empty report. Round 284: an
    interactive read passes its own timeout, inside its budget."""
    resp = requests.get(url, timeout=300 if timeout is None else timeout)
    if resp.status_code >= 400:
        raise MsadsError(f"the report download answered HTTP {resp.status_code}", status=resp.status_code)
    try:
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise MsadsError("the report zip holds no file")
        raw = zf.read(names[0])
    except zipfile.BadZipFile as e:
        raise MsadsError("the report download is not a zip file") from e
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise MsadsError("the report file is not UTF-8 text") from e


_FOOTER = re.compile(r"^\s*[@©]?\s*\d{4}\s+Microsoft Corporation", re.I)


def parse_csv(text: str, columns: list[str]) -> list[dict]:
    """Report CSV to rows of raw strings keyed by column name. Strips the
    header block ("Report Name: ...", "Rows: N" and the rest) and the
    copyright footer Microsoft adds. When the header says how many rows
    there are, the count must match: a short file is an error.
      https://learn.microsoft.com/en-us/advertising/guides/reports?view=bingads-13"""
    if not isinstance(text, str):
        raise MsadsError("the report file is not text")
    reader = list(csv.reader(io.StringIO(text)))
    want = [c.strip() for c in columns]
    head = None
    declared = None
    for i, row in enumerate(reader):
        cells = [c.strip() for c in row]
        if len(cells) == 1:
            m = re.match(r"^Rows:\s*([0-9,]+)\s*$", cells[0])
            if m:
                declared = int(m.group(1).replace(",", ""))
        if cells and cells[0] == want[0] and set(want) <= set(cells):
            head = i
            break
    if head is None:
        raise MsadsError("the report file has no column header row naming the requested columns")
    names = [c.strip() for c in reader[head]]
    out = []
    for row in reader[head + 1:]:
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) == 1 and _FOOTER.match(row[0]):
            continue
        if len(row) != len(names):
            raise MsadsError(f"a report row has {len(row)} cells where the header has {len(names)}")
        out.append({names[j]: row[j] for j in range(len(names))})
    if declared is not None and declared != len(out):
        raise MsadsError(f"the report header says {declared} rows and the file holds {len(out)}")
    return out


def run_report(token: str, provider: str, customer_id: str, account_id: str, request: dict,
               columns: list[str]) -> list[dict]:
    """Submit, poll, download, unzip, parse."""
    rid = submit(token, provider, customer_id, account_id, request)
    url = poll(token, provider, customer_id, account_id, rid)
    if url is None:
        return []
    return parse_csv(download(url), columns)


# ------------------------------------------------------------------ change history (round 284)

# Round 284 (M2 slice 6): the account's change history, read on demand.
# SearchCampaignChangeHistoryReportRequest has no Aggregation; DateTime is
# its only required column. Microsoft says a change can take about an hour
# to appear.
#   https://learn.microsoft.com/en-us/advertising/reporting-service/searchcampaignchangehistoryreportrequest?view=bingads-13
#   https://learn.microsoft.com/en-us/advertising/reporting-service/searchcampaignchangehistoryreportcolumn?view=bingads-13
CHANGE_HISTORY_TYPE = "SearchCampaignChangeHistoryReportRequest"
CHANGE_HISTORY_COLUMNS = ["DateTime", "ChangedBy", "Tool", "ItemChanged", "AttributeChanged", "HowChanged",
                          "OldValue", "NewValue", "CampaignName", "CampaignId", "AdGroupName", "AdGroupId",
                          "EntityName", "EntityId"]


def change_history_request(account_id: str, start: dt.date, end: dt.date, time_zone: str = "",
                           campaign_ids: list[str] | None = None) -> dict:
    """The change history ReportRequest: report_request's shape without
    Aggregation (this report has none)."""
    req = report_request(CHANGE_HISTORY_TYPE, CHANGE_HISTORY_COLUMNS, account_id, start, end, time_zone,
                         campaign_ids, name="sept change history")
    req["ReportRequest"].pop("Aggregation", None)
    return req


def poll_once(token: str, provider: str, customer_id: str, account_id: str, request_id: str):
    """One PollGenerateReport: ("pending", None), ("ready", url or None when
    Microsoft has no data), or MsadsError for Error or an unreadable answer."""
    data = call(POLL_URL, {"ReportRequestId": request_id}, token, provider, customer_id, account_id)
    st = data.get("ReportRequestStatus")
    if not isinstance(st, dict):
        raise MsadsError("PollGenerateReport returned no ReportRequestStatus")
    status = str(st.get("Status") or "")
    if status == "Pending":
        return "pending", None
    if status == "Success":
        url = st.get("ReportDownloadUrl")
        return "ready", (str(url) if url else None)
    if status == "Error":
        raise MsadsError("Microsoft could not build the change history", kind="report_error")
    raise MsadsError(f"the report request has an unreadable status {status[:40]!r}", kind="report_error")


HISTORY_MAX_BYTES = 20_000_000   # the zip, and the file inside it


def download_bounded(url: str, deadline: float, max_bytes: int = HISTORY_MAX_BYTES) -> str:
    """Review R284-S2/T3: the interactive download. https only, no
    redirects, streamed against one overall deadline (time.monotonic()) and
    a byte cap on the zip and on the file inside it. Nothing in it is run:
    it is unzipped, decoded and parsed as CSV."""
    if not str(url or "").lower().startswith("https://"):
        raise MsadsError("the report download address is not https")
    left = deadline - time.monotonic()
    if left <= 0:
        raise _out_of_time()
    resp = requests.get(url, timeout=(min(5.0, left), min(10.0, left)), stream=True, allow_redirects=False)
    try:
        if resp.status_code >= 300:
            raise MsadsError(f"the report download answered HTTP {resp.status_code}", status=resp.status_code)
        buf = io.BytesIO()
        for chunk in resp.iter_content(65536):
            buf.write(chunk)
            if buf.tell() > max_bytes:
                raise MsadsError("the change history file is too large to show here")
            if time.monotonic() > deadline:
                raise _out_of_time()
    finally:
        resp.close()
    try:
        zf = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
        infos = [i for i in zf.infolist() if not i.filename.endswith("/")]
        if not infos:
            raise MsadsError("the report zip holds no file")
        if infos[0].file_size > max_bytes:
            raise MsadsError("the change history file is too large to show here")
        raw = zf.read(infos[0])
    except zipfile.BadZipFile as e:
        raise MsadsError("the report download is not a zip file") from e
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise MsadsError("the report file is not UTF-8 text") from e


# ------------------------------------------------------------------ values

def _blank(v) -> bool:
    return v is None or str(v).strip() in ("", "--", "-")


def _clean(v) -> str:
    return str(v).strip().replace(",", "").replace(" ", "")


def integer(v) -> int | None:
    """"1,234" -> 1234; "--" and "" -> None."""
    if _blank(v):
        return None
    s = _clean(v)
    try:
        return int(Decimal(s))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"not a whole number: {str(v)[:30]!r}") from e


def number(v) -> float | None:
    if _blank(v):
        return None
    s = _clean(v).rstrip("%")
    try:
        return float(Decimal(s))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"not a number: {str(v)[:30]!r}") from e


def money(v) -> Decimal | None:
    """Plain currency, as a Decimal rounded half up to cents ("1,234.567" ->
    Decimal("1234.57")). A currency sign is tolerated."""
    if _blank(v):
        return None
    s = re.sub(r"^[^0-9\-.]+", "", _clean(v))
    try:
        return Decimal(s).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"not an amount: {str(v)[:30]!r}") from e


def percent(v) -> float | None:
    """A percent column as a fraction: "2.13%" or "2.13" -> 0.0213. A bound
    such as "<10%" is not a value (None), never the bound."""
    if _blank(v):
        return None
    s = _clean(v)
    if s.startswith(("<", ">")):
        return None
    s = s.rstrip("%").strip()
    try:
        return float(Decimal(s) / Decimal(100))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"not a percent: {str(v)[:30]!r}") from e


def iso_date(v) -> str:
    """TimePeriod for a daily row: "2026-09-01" or "9/1/2026" -> "2026-09-01"."""
    s = str(v or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
    raise ValueError(f"not a report date: {s[:30]!r}")


def flag(v) -> bool | None:
    if isinstance(v, bool):
        return v
    s = str(v or "").strip().lower()
    return True if s == "true" else False if s == "false" else None
