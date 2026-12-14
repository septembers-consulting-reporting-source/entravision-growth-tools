"""Central configuration. Everything tunable lives here or in env vars.

No secrets in this file, ever. Secrets live in GCP Secret Manager and are
resolved at runtime by auth.py.
"""

import os

GCP_PROJECT = os.environ.get("GCP_PROJECT", "")

# Control plane: the same registry Google Sheet as the n8n build.
REGISTRY_SHEET_ID = os.environ.get("SEPT_REGISTRY_SHEET_ID", "")

# Which control plane the pipeline reads. "sheet" (default) is the registry
# sheet with the Firestore identity overlay; "firestore" is Firestore alone,
# post-cutover. An env var rather than a code path so the cutover is one
# `gcloud run services update` and the rollback is the same command backwards
# -- a cutover you cannot reverse in one minute is not a cutover, it is a bet.
CONTROL_PLANE = os.environ.get("SEPT_CONTROL_PLANE", "sheet").strip().lower()
REGISTRY_RANGE = "registry!A1:AZ200"

# BigQuery
BQ_DATASET = os.environ.get("BQ_DATASET", "sept_reporting")
BQ_LOCATION = os.environ.get("BQ_LOCATION", "US")

# API versions. Bump twice a year, January and July.
GADS_API_VERSION = os.environ.get("GADS_API_VERSION", "v25")
# Round 317 (Meta 1a): Graph API v26.0 (Meta, July 29 2026). v20.0 retires
# Sep 24 2026; v26's request rules reach every version on Oct 27 2026.
META_API_VERSION = (os.environ.get("META_API_VERSION") or "").strip() or "v26.0"  # R317-5: empty is unset

# Lookback windows in days. Rolling full-replace per run so restated
# conversions self-correct.
LOOKBACK_SUMMARY = int(os.environ.get("LOOKBACK_SUMMARY", "90"))
LOOKBACK_DETAIL = int(os.environ.get("LOOKBACK_DETAIL", "30"))
# Round 111: the GA4 Overview's landing page and event cubes. 60 days is the
# longest window the Overview compares (28 days against the 28 before it,
# with room for the provisional days); longer would only add cardinality.
LOOKBACK_OVERVIEW = int(os.environ.get("LOOKBACK_OVERVIEW", "60"))

# Round 124 (Codex's full circle build, L05): a repair re-read. The portal's
# collection check finds days no successful read covered (a pipeline down for
# longer than a report's window leaves a hole the next run cannot reach) and
# asks for one client's platform to be read again over enough days to cover
# them: /run?platform=meta&client=slug&days=45. The override lives for that
# one request only (a context variable, so a concurrent request on the same
# instance keeps its own windows) and only ever widens a window.
import contextlib as _contextlib
import contextvars as _contextvars

REPAIR_MAX_DAYS = 366  # Meta's daily publication refuses more than a year
_AT_LEAST = _contextvars.ContextVar("sept_lookback_at_least", default=0)


def lookback(kind: str) -> int:
    """The pull and replace window for a report kind (summary, detail,
    overview), widened by a repair re-read when one is running."""
    base = {"summary": LOOKBACK_SUMMARY, "detail": LOOKBACK_DETAIL,
            "overview": LOOKBACK_OVERVIEW}.get(kind, LOOKBACK_SUMMARY)
    return max(base, _AT_LEAST.get())


def lookback_floor() -> int:
    """The repair re-read's window for this request, 0 when none."""
    return _AT_LEAST.get()


@_contextlib.contextmanager
def lookback_at_least(days: int):
    """Every window read inside this block covers at least `days` days."""
    token = _AT_LEAST.set(max(0, min(int(days), REPAIR_MAX_DAYS)))
    try:
        yield
    finally:
        _AT_LEAST.reset(token)

# Meta attribution. 7d_view and 28d_view were removed 2026-01-12. Do not re-add.
META_ATTRIBUTION_WINDOWS = ["1d_view", "7d_click"]

# Write path. Master switch. When false, every mutation is refused regardless
# of registry state. A service can be deployed and trusted for reads long
# before it is trusted to change an account, and during an incident you want
# one place to stop all writes without touching ten registry rows.
WRITE_ENABLED = os.environ.get("SEPT_WRITE_ENABLED", "false").strip().lower() in {"true", "yes", "1"}

# Alerting. All optional: a missing alert channel must never block a deploy or
# take down a run. These are September's own defaults; each agency picks its
# own channel on its alerts page (round 120: Slack, Google Chat, email or
# Asana; Telegram is gone, Jefe Sep 25 2026). Email is sent from a mailbox
# the agency signs in to on that page (round 121); there is no mail server
# setting anywhere.
SLACK_WEBHOOK = os.environ.get("SEPT_ALERT_WEBHOOK", "")
# Generic {"text": ...} endpoint: Teams, Google Chat, Zapier, n8n, anything.
ALERT_WEBHOOK = os.environ.get("SEPT_ALERT_GENERIC_WEBHOOK", "")

# Secret Manager naming convention. One secret per pooled credential,
# one secret per exception client token.
SECRET_GADS_DEV_TOKEN = "gads-developer-token"
SECRET_GOOGLE_OAUTH_CLIENT = "google-oauth-client"        # JSON: {client_id, client_secret}
SECRET_GADS_AGENCY_REFRESH = "gads-agency-refresh-token"  # MCC owner refresh token
SECRET_META_AGENCY_TOKEN = "meta-agency-system-user"      # agency BM system user token

# Personal identity path. One token per PLATFORM, not per client: a user token
# reaches every ad account that user has a role on, so a single secret covers
# every client who added Jefe's login to their account instead of granting BM
# partner access. This is the common case for clients who will not do BM work.
SECRET_META_USER_TOKEN = "meta-user-token"                # Jefe's FB user, long-lived
SECRET_GADS_USER_REFRESH = "gads-user-refresh-token"      # Jefe's Google user, no MCC


def gads_client_secret_name(slug: str) -> str:
    """Per-client Google refresh token (client-provided email path)."""
    return f"gads-refresh-{slug}"


def meta_client_secret_name(slug: str) -> str:
    """Per-client Meta token. ONE name, defined here, used by both the portal
    (which writes it at OAuth callback) and auth.py (which reads it at run
    time). The gads-refresh-user incident was exactly this function's failure
    mode -- writer and reader each inventing a name -- so any change here must
    change both sides by construction."""
    return f"meta-refresh-{slug}"


# Round 8: video creative lives in Cloud Storage (Firestore documents cap at
# one megabyte; a video is not a document). deploy.sh ensures the bucket and
# the service account's objectAdmin on it. Empty GCP_PROJECT means no bucket,
# and the video features say "not provisioned" instead of guessing.
STUDIO_BUCKET = os.environ.get(
    "SEPT_STUDIO_BUCKET", f"{GCP_PROJECT}-studio-media" if GCP_PROJECT else "")


CLIENT_PIN_MARK = "__r"   # round 1002 (C3): never in a slug, so a pin name names one client


def client_pin_name(base: str, now=None, token: str | None = None) -> str:
    """Round 1002 (connectors review C3): the secret a client link sign in is
    kept under: its own name beside the client's fixed one (base), so adding
    it moves nothing that reads the fixed name or another pin. A connection
    reads it only once the person picks that connection on the chooser."""
    import datetime as _dt
    import secrets as _sec
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y%m%d%H%M%S")
    tail = token if token is not None else _sec.token_hex(4)
    return f"{base}{CLIENT_PIN_MARK}{stamp}{tail}"


def is_client_secret(base: str, ref: str, pinned_only: bool = False) -> bool:
    """The ref (a name, or a name and version) is the client's own secret:
    its fixed name (base) or one of its round 1002 pin names. pinned_only
    asks for a pin name at an exact version, which is what a chooser signs."""
    import re
    name, _, ver = str(ref or "").partition("/versions/")
    if ver and not re.fullmatch(r"[1-9][0-9]*", ver):
        return False
    pin = re.fullmatch(re.escape(base) + re.escape(CLIENT_PIN_MARK) + r"[0-9]{14}[0-9a-f]{8}", name) is not None
    if pinned_only:
        return pin and bool(ver)
    return pin or name == base


def client_secret_ref(client: dict, platform: str) -> str:
    """Use the committed connection pointer; legacy records keep their fixed name.

    A numeric Secret Manager version is immutable. Never fall back to latest
    when a recorded version cannot be read: that could be another attempt.
    """
    slug = client["client_slug"]
    fallback = meta_client_secret_name(slug) if platform == "meta" else gads_client_secret_name(slug)
    return str(client.get(platform + "_secret_ref") or fallback)


def secret_resource_name(name: str) -> str:
    """A secret name, optionally pinned to a numeric version, in this project."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/versions/[1-9][0-9]*)?", name):
        raise ValueError("Invalid secret reference")
    suffix = "" if "/versions/" in name else "/versions/latest"
    return f"projects/{GCP_PROJECT}/secrets/{name}{suffix}"
