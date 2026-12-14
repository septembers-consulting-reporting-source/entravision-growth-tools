"""Credential resolution. This module is the answer to the multi-email problem.

Three auth paths, resolved per client per platform at runtime:

  Google Ads
    mode 'mcc'    -> agency refresh token (MCC owner) + login-customer-id header
    mode 'user'   -> Jefe's OWN Google identity, for accounts where the client
                     added his email as a user rather than linking to the MCC.
                     One pooled secret covers every such client. No
                     login-customer-id: the authorising user has direct access.
    mode 'client' -> THAT client's refresh token from Secret Manager, captured
                     once via scripts/onboard_google_client.py with the client
                     logging in under THEIR email. No login-customer-id needed.

  Meta
    mode 'agency' -> agency system user token (partner access via your BM)
    mode 'user'   -> Jefe's OWN Facebook user token, for accounts where the
                     client added his login to their BM or ad account. One
                     pooled secret covers every such client.
                     Caveat: user tokens expire after ~60 days. See
                     meta_token_days_left() and the expiry alert in main.py.
    mode 'client' -> client-owned system user token stored per slug

  GA4
    mode 'service_account' (default) -> the Cloud Run service account via ADC.
                     Never expires, depends on no one person, but somebody with
                     Administrator on the property must grant it Viewer.
    mode 'user'   -> reads GA4 as Jefe, using the same pooled Google refresh
                     token as gads_mode=user. One login, one token, both scopes.
                     Exists because a Viewer cannot grant the service account
                     anything, which is the common case on a client property.

  BigQuery + Sheets
    Always the Cloud Run service account via Application Default Credentials.
    The registry sheet must be shared with it regardless of any client mode.

Runtime credential selection per row of the registry is the thing n8n could
not do. Here it is ~40 lines.
"""

from __future__ import annotations

import json
import re
import time

import google.auth
import google.auth.transport.requests
import requests
from google.cloud import secretmanager

from . import config

_secret_client = None
_secret_cache: dict[str, tuple[str, float]] = {}
_google_token_cache: dict[str, tuple[str, float]] = {}
_sa_creds = None

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
SA_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/analytics.readonly",
    "https://www.googleapis.com/auth/bigquery",
    # Tag Manager, READ ONLY, by design: the client adds the service
    # account to their container as a user with Read, the same way they
    # share a GA4 property with it. No OAuth scope on the consent screen,
    # so the pending app verification is untouched.
    "https://www.googleapis.com/auth/tagmanager.readonly",
]


# Round 119 (Claude, on Codex R118-07). A cached secret now ages out. The
# pipeline is its own long lived service: when a client reconnects, the
# portal writes a new refresh token version and asks this service to pull,
# and a value cached for the life of the process would keep sending the dead
# token until the instance happened to restart. Ten minutes bounds that for
# the scheduled runs; forget_client() clears it at once for the pull a
# reconnect asks for.
SECRET_TTL_SECONDS = 600.0


def get_secret(name: str, fresh: bool = False) -> str:
    """Fetch a secret with a bounded RPC; cache successful reads only, for
    SECRET_TTL_SECONDS.

    Render paths resolve optional connections here. SDK retry defaults can
    otherwise stall a page for a minute per missing/unavailable credential.
    Scheduled callers may retry the operation on their next pass.

    fresh=True skips the cache (round 121: an alert reads its channel's
    secret as it is now, so a mailbox signed in again is used at once).
    """
    global _secret_client
    hit = None if fresh else _secret_cache.get(name)
    if hit is not None:
        value, expires = hit if isinstance(hit, tuple) else (hit, float("inf"))
        if time.time() < expires:
            return value
    if _secret_client is None:
        _secret_client = secretmanager.SecretManagerServiceClient()
    path = config.secret_resource_name(name)
    value = _secret_client.access_secret_version(name=path, timeout=3, retry=None).payload.data.decode("utf-8").strip()
    _secret_cache[name] = (value, time.time() + SECRET_TTL_SECONDS)
    return value


def forget_client(slug: str) -> int:
    """Drop every cached credential that belongs to one client: its secrets
    (gads-refresh-<slug>, meta-refresh-<slug>, shopify-token-<slug>) and the
    access tokens minted from them. Called when a pull is asked for that one
    client, which is what a reconnect does. Returns how many were dropped."""
    if not slug:
        return 0
    def mine(k) -> bool:
        name = str(k).split("/versions/")[0]
        # Round 1002 (C3): a pin name (<fixed>__r<stamp>) is this client's too.
        return k == slug or name.endswith("-" + slug) or ("-" + slug + config.CLIENT_PIN_MARK) in name
    dropped = 0
    for cache in (_secret_cache, _google_token_cache):
        for k in [k for k in cache if mine(k)]:
            cache.pop(k, None)
            dropped += 1
    return dropped


def sa_access_token() -> str:
    """Access token for the attached service account (ADC). Used for Sheets,
    GA4 Data API and BigQuery REST. Auto-refreshes when near expiry."""
    global _sa_creds
    if _sa_creds is None:
        _sa_creds, _ = google.auth.default(scopes=SA_SCOPES)
    if not _sa_creds.valid:
        _sa_creds.refresh(google.auth.transport.requests.Request())
    return _sa_creds.token


_sa_drive_creds = None


def sa_drive_token() -> str:
    """Access token for the service account, scoped to Drive READ ONLY.

    Round 102 (Jefe: pull client creative straight from the Drive their team
    already shares it in). Its own credential object, deliberately not added
    to SA_SCOPES: reporting reads should not silently carry Drive access,
    and Drive import should not depend on the reporting scope list. Access
    is granted the same way as the registry sheet: someone shares the folder
    with the service account, read only, no password and no OAuth consent.
    """
    # Round 102e, found live: on Cloud Run, Compute credentials can IGNORE
    # the scopes argument and mint the default cloud-platform token, which
    # Drive answers with the same 403 an unshared folder gets. The metadata
    # server itself takes scopes explicitly, so ask it directly and leave
    # the library out of the question. google.auth stays as the fallback
    # for local development, where there is no metadata server.
    import time as _t

    import requests as _rq
    global _sa_drive_creds
    now = _t.monotonic()
    if isinstance(_sa_drive_creds, tuple) and _sa_drive_creds[1] > now + 60:
        return _sa_drive_creds[0]
    try:
        r = _rq.get("http://metadata.google.internal/computeMetadata/v1/"
                    "instance/service-accounts/default/token",
                    params={"scopes":
                            "https://www.googleapis.com/auth/drive.readonly"},
                    headers={"Metadata-Flavor": "Google"}, timeout=5)
        r.raise_for_status()
        tok = r.json()
        _sa_drive_creds = (tok["access_token"],
                           now + float(tok.get("expires_in", 300)))
        return _sa_drive_creds[0]
    except Exception:  # noqa: BLE001 - no metadata server: local development
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/drive.readonly"])
        creds.refresh(google.auth.transport.requests.Request())
        return creds.token


def sa_email() -> str:
    """The service account's address, for the message that tells a human
    what to share. Falls back to the deployed account's known address when
    the credential object does not carry one (user ADC in development)."""
    return "sept-reporting@septembers-ops.iam.gserviceaccount.com"


class GoogleSignInFailed(RuntimeError):
    """Round 772. Google did not give an access token for a stored sign in
    (an expired or revoked refresh token, a wrong client). A RuntimeError, as
    before, so every caller that caught one still does; the Campaign Studio
    publish answers it in plain words instead of "Request failed (500)"."""


def _refresh_google_oauth(refresh_token: str) -> str:
    """Exchange a stored refresh token for a short-lived access token."""
    oauth = json.loads(get_secret(config.SECRET_GOOGLE_OAUTH_CLIENT))
    resp = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": oauth["client_id"],
            "client_secret": oauth["client_secret"],
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    body = resp.json()
    if "access_token" not in body:
        raise GoogleSignInFailed(f"Google token refresh failed: {body.get('error_description', body)}")
    return body["access_token"]


class UnresolvedIdentityError(RuntimeError):
    """A connection that does not say how it is reached.

    2026-09-10. resolve_gads_identity used to turn a missing mode into "mcc"
    and resolve_meta_secret into "agency": a record that said nothing was
    silently sent out as September's manager or September's business over an
    account those identities may not touch. The first production run after the
    project reached Explorer access made the cost concrete: a 403 that reads
    as the client's permissions when it is our guess. A missing or unknown
    mode now refuses, by name, and the refusal lands in run_log where the
    portal's cards can print it. The fix for a refused client is recorded by
    the portal's own connect flow, which always writes an explicit mode.
    """


def resolve_gads_identity(client: dict) -> tuple[str, str, str | None]:
    """Decide WHICH credential and header set a registry row gets.

    Pure: no network, no secrets, no SDK. Split out from google_ads_headers so
    the branching that decides whose account gets called can be tested without
    credentials, because getting this wrong means calling the wrong client's
    account with the wrong identity.

    Returns (cache_key, secret_name, login_customer_id_or_None).
    """
    mode = str(client.get("gads_mode") or "").strip().lower()
    slug = str(client.get("client_slug") or "a client")

    if mode == "mcc":
        login = str(client.get("gads_login_customer_id") or "").strip()
        if not login:
            raise UnresolvedIdentityError(
                f"{slug}: gads_mode is mcc and gads_login_customer_id is empty. "
                "Manager access with no manager named would go out as the agency "
                "identity with no manager context, which comes back as a 403 that "
                "blames the account. Record the manager id, or reconnect Google "
                "Ads in the portal to record how the account is actually reached.")
        return ("agency", config.SECRET_GADS_AGENCY_REFRESH, login.replace("-", ""))

    if mode == "user":
        # Pooled personal identity. No login-customer-id: the authorising user
        # has direct access rather than manager access.
        return ("user", config.SECRET_GADS_USER_REFRESH, None)

    if mode == "client":
        # Client-owned refresh token, one per slug. Round 127: when that sign
        # in reaches the account through a manager (an agency connecting its
        # clients from the connections page), the manager is named, as Google
        # requires; a direct connection names none.
        login = re.sub(r"[^0-9]", "", str(client.get("gads_client_login_id") or ""))
        secret = config.client_secret_ref(client, "gads")
        # A new pinned version must never reuse an old version's access token.
        # Round 130: an extra account's view (src/accounts.views) names its
        # own key, so an unpinned sign in of another account never shares the
        # client's cached token.
        cache_key = secret if "/versions/" in secret else str(client.get("_cache_key") or client["client_slug"])
        return (cache_key, secret, login or None)

    raise UnresolvedIdentityError(
        f"{slug}: gads_mode is {mode!r}; expected mcc, user or client. No credential "
        "was chosen. This used to fall back to mcc, which sent requests as "
        "September's manager over accounts it does not manage. Reconnecting Google "
        "Ads in the portal records the mode.")


def google_ads_headers(client: dict) -> dict:
    """Resolve Google Ads auth for one registry row.

    Cached per identity (agency, pooled user, or each client slug) with a 50
    minute TTL, under Google's 60 minute access token life.
    """
    cache_key, secret_name, login_customer_id = resolve_gads_identity(client)

    token, exp = _google_token_cache.get(cache_key, (None, 0.0))
    if token is None or time.time() > exp:
        token = _refresh_google_oauth(get_secret(secret_name))
        _google_token_cache[cache_key] = (token, time.time() + 50 * 60)

    headers = {
        "Authorization": f"Bearer {token}",
        "developer-token": get_secret(config.SECRET_GADS_DEV_TOKEN),
        "Content-Type": "application/json",
    }
    if login_customer_id:
        headers["login-customer-id"] = login_customer_id
    return headers


def google_access_token(client: dict) -> str:
    """The same Google OAuth access token google_ads_headers uses, alone.

    Round 37: the Data Manager API is a different host with a different
    scope and NO developer token header, so it needs the bearer without
    the Google Ads envelope around it. Same identity resolution, same
    cache, so a client that can be read by Google Ads is the same client
    whose customer list this builds."""
    cache_key, secret_name, _login = resolve_gads_identity(client)
    token, exp = _google_token_cache.get(cache_key, (None, 0.0))
    if token is None or time.time() > exp:
        token = _refresh_google_oauth(get_secret(secret_name))
        _google_token_cache[cache_key] = (token, time.time() + 50 * 60)
    return token


def resolve_ga4_identity(client: dict) -> str | None:
    """Which credential reads this client's GA4 property.

    Returns the Secret Manager secret name for user mode, or None for the
    Cloud Run service account.

    The service account never expires and depends on no one person, which makes
    it the better answer when you can use it. But it is a robot: somebody with
    Administrator on the property must grant it access, and a Viewer cannot.

    user mode closes that gap by reading GA4 as YOU, so Viewer access is enough
    and nobody has to add anything. Same pooled Google identity as
    gads_mode=user, because it is the same login and one refresh token carries
    both scopes.
    """
    # GA4 keeps a default where Google Ads and Meta refuse one, deliberately:
    # the service account is September acting as ITSELF. It reads a property
    # only where that property granted it access, so a blank mode fails closed
    # rather than borrowing someone else's identity. The dangerous defaults
    # were the ones that impersonated a manager or a business.
    mode = (client.get("ga4_mode") or "service_account").strip().lower()
    if mode == "user":
        return config.SECRET_GADS_USER_REFRESH
    if mode == "client":
        # A DIFFERENT Google identity per client. Agencies routinely get access
        # under a client-domain address (christopher.hill@client.org) rather
        # than their own, and that login sees the client's properties while the
        # agency login sees nothing. One pooled token cannot express that.
        # Same secret convention as gads_mode=client, so one onboard run per
        # identity covers Ads and Analytics for that client.
        return config.client_secret_ref(client, "ga4")
    return None


def ga4_access_token(client: dict) -> str:
    """Bearer token for the GA4 Data API for one registry row."""
    secret = resolve_ga4_identity(client)
    if secret is None:
        return sa_access_token()
    # Key the cache on the SECRET, not a fixed string. Two clients on two
    # different identities must never share a cached access token.
    token, exp = _google_token_cache.get(secret, (None, 0.0))
    if token is None or time.time() > exp:
        token = _refresh_google_oauth(get_secret(secret))
        _google_token_cache[secret] = (token, time.time() + 50 * 60)
    return token


def _reads_ga4(client: dict) -> bool:
    """True when the daily GA4 run reads this client: the registry's own rule
    (registry.for_platform, GA4 turned on and a property recorded), so the
    identity and the run that reads never disagree (review R733-B2)."""
    # The registry's own set (registry._TRUTHY), copied because the portal
    # stages this module without registry; tests/test_round733 pins the two.
    on = str(client.get("ga4_enabled") or "").strip().lower() in _GA4_TRUTHY
    return on and bool(str(client.get("ga4_property_id") or "").strip())


_GA4_TRUTHY = frozenset({"true", "yes", "y", "1"})


def resolve_gtm_identity(client: dict) -> str | None:
    """Which credential reads this client's Tag Manager container. Pure.

    A client that GA4 reads: the GA4 identity, exactly as before (round 111).
    Round 733 (circles audit Nov 7, rank 12): a client connected with Google
    Ads alone picked its container with the Google login it connected, so
    that same login reads it (gads_mode client: its own refresh token; user:
    the pooled personal login). A manager connection (mcc) or no Google Ads
    sign in falls back to the service account, as a client without GA4 did
    before, so a container is never read as the agency's manager identity.
    Returns the secret name, or None for the service account."""
    if _reads_ga4(client):
        return resolve_ga4_identity(client)
    mode = str(client.get("gads_mode") or "").strip().lower()
    if mode == "client":
        # Review R733-B1: only the client's OWN Google sign in (the secret the
        # portal's connect stores per client, pinned or not). An account the
        # agency assigned from its connections page is recorded as client mode
        # pointing at the agency's shared login, which can read every container
        # the agency can; that login never reads a client's container here.
        ref = config.client_secret_ref(client, "gads")
        own = config.gads_client_secret_name(str(client.get("client_slug") or ""))
        # Round 1002 (C3): a client link sign in is kept under a pin name
        # beside the fixed one, and is the client's own as much as it is.
        return ref if config.is_client_secret(own, ref) else None
    if mode == "user":
        return config.SECRET_GADS_USER_REFRESH
    return None


def gtm_access_token(client: dict) -> str:
    """Bearer token for the Tag Manager API, read only: the identity
    resolve_gtm_identity names (a connected client or user login, whose
    refresh token carries tagmanager.readonly once consented), else the
    service account. One identity per client for every Google read."""
    secret = resolve_gtm_identity(client)
    if secret is None:
        return sa_access_token()
    token, exp = _google_token_cache.get(secret, (None, 0.0))
    if token is None or time.time() > exp:
        token = _refresh_google_oauth(get_secret(secret))
        _google_token_cache[secret] = (token, time.time() + 50 * 60)
    return token


def resolve_meta_secret(client: dict) -> str:
    """Which Meta secret a registry row gets. Pure, same reasoning as above.

    Same refusal rule as Google Ads: a missing or unknown mode names itself
    instead of silently becoming the agency system user, a credential that
    reads every connected account and therefore must never be a guess.
    """
    mode = str(client.get("meta_mode") or "").strip().lower()
    if mode == "agency":
        return config.SECRET_META_AGENCY_TOKEN
    if mode == "user":
        return config.SECRET_META_USER_TOKEN
    if mode == "client":
        return config.client_secret_ref(client, "meta")
    raise UnresolvedIdentityError(
        f"{client.get('client_slug', 'a client')}: meta_mode is {mode!r}; expected "
        "agency, user or client. No credential was chosen. Reconnecting Meta in the "
        "portal records the mode.")


def meta_token(client: dict) -> str:
    return get_secret(resolve_meta_secret(client))


def meta_token_days_left(token: str | None = None) -> int | None:
    """Days until a Meta user token expires, or None if it never does.

    System user tokens do not expire on a timer. User tokens do, at roughly 60
    days, and Meta gives no refresh token for them: you re-run the login flow.
    That makes silent expiry the single most likely way this pipeline dies, so
    the number is checked on every run rather than discovered from a client.
    """
    import datetime as _dt

    expires = meta_token_expires_at(token)
    if not expires:              # 0 means never expires (system user token)
        return None
    delta = _dt.datetime.utcfromtimestamp(expires) - _dt.datetime.utcnow()
    return max(0, delta.days)


def meta_token_expires_at(token: str | None = None) -> int | None:
    """Round 667: when a Meta user token ends, as Meta's own epoch seconds,
    or None when it never does. One token, one end: the alert about it is
    keyed on this, so it is told once per token rather than once per run."""
    tok = token or get_secret(config.SECRET_META_USER_TOKEN)
    resp = requests.get(
        f"https://graph.facebook.com/{config.META_API_VERSION}/debug_token",
        params={"input_token": tok, "access_token": tok},
        timeout=30,
    )
    body = resp.json()
    data = body.get("data") if isinstance(body, dict) else None
    # Review R667-B1: an error reply (an expired token debugging itself, a
    # rate limit) is not "never expires"; it is a check that did not answer.
    if not isinstance(data, dict) or (isinstance(body, dict) and body.get("error")):
        raise RuntimeError("Meta did not describe the token")
    if data.get("is_valid") is False:
        raise RuntimeError("Meta says the token is not valid")
    # Review C667-1: only an explicit zero means a token that never ends. A
    # reply with no expiry (missing, null or empty) is a check that did not
    # answer, so the warnings about the token in use stay open.
    raw = data.get("expires_at")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise RuntimeError("Meta did not say when the token ends")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise RuntimeError("Meta gave an unreadable token end")
    try:
        expires = int(raw)
    except (TypeError, ValueError):
        raise RuntimeError("Meta gave an unreadable token end") from None
    if expires < 0:
        raise RuntimeError("Meta gave an unreadable token end")
    return expires or None
