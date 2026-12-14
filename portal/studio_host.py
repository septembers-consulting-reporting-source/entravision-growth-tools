"""The Studio's host: identity, storage, context, validation, publication.

2026-09-10, round 6. The Google Studio package (portal/studio_service.py and
the three static files) is a boundary by design: it validates plans and
routes requests, and it refuses to contain credentials, persistence or a
Google client. Everything it requires from its host is implemented here, on
the portal's existing rails rather than new ones:

  identity        _mark_author, the same gate that decides who may write to a
                  client's decision timeline. A forwarded share link reads
                  reports; it does not open the Studio. Reads included: the
                  drafts and media in here are September's working material,
                  not the published report.
  csrf            mark_sign, the existing per-client per-person token, sent
                  back as X-CSRF-Token. One CSRF scheme in the portal, not two.
  drafts, media   Firestore under the client document, media chunked because
                  a decoded image outgrows a single document. Bytes are
                  decoded with Pillow before anything is stored: the browser's
                  claimed MIME and dimensions are never trusted.
  approvals       a validate mints a server-held approval bound to the exact
                  plan digest; publish resolves it server side. No operation
                  array ever crosses the browser boundary inbound.
  idempotency     a create-only Firestore claim, the same pattern that ended
                  the client-creation race in round 5. A double-clicked
                  publish returns the first result instead of a second campaign.
  execution       src/write: the seven guards, the audited builders. This
                  module builds NOTHING that bypasses them, and the master
                  switch SEPT_WRITE_ENABLED gates every mutation exactly as it
                  gates every other write in the system.

Approval tokens are stored hashed. A Firestore read (a backup, a console
screenshot) must never yield a value that publishes a campaign.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import re
import secrets
import threading
import time
import urllib.parse

import requests

try:
    import budgets as _budgets
except ImportError:  # pragma: no cover - repo layout
    from portal import budgets as _budgets
try:
    import cm_host as _cm_host
except ImportError:  # pragma: no cover - repo layout
    from portal import cm_host as _cm_host

MEDIA_MAX_BYTES = 5120 * 1024          # the package's own per-image cap
MEDIA_MAX_DIMENSION = 8192             # nothing legitimate is larger
MEDIA_MAX_COUNT = 100                  # per client library, bounded listing
STATE_MAX_BYTES = 200_000              # a draft is a form, not a dataset
CHUNK_BYTES = 900_000                  # under Firestore's document ceiling
VALIDATE_MAX_IMAGE_BYTES = 20 * 1024 * 1024  # inline validate payload bound
APPROVAL_TTL_SECONDS = 3600            # a validated plan is fresh for an hour

# Round 104g: the two roles the crop tool produces (portrait 4:5, landscape
# logo 4:1) file under their own names instead of masquerading as a
# landscape image. The role is the library's filing label; the campaign
# plan names the Google field type when it links the asset.
ROLES = ("MARKETING_IMAGE", "SQUARE_MARKETING_IMAGE", "LOGO",
         "PORTRAIT_MARKETING_IMAGE", "LANDSCAPE_LOGO")

APPROVALS = "studio_approvals"
MANAGE_PREFS = "manage_view_prefs"
PUBLISHES = "studio_publishes"
LOCKS = "studio_draft_locks"
STATE = "studio_state"
MEDIA = "studio_media"
VIDEOS = "studio_videos"
HTMLS = "studio_html"
# Round 102c: raised from 256 MB the day it met real creative. Jared's
# Round 2 UGC masters are 276 and 282 MB, so the first genuine videos
# this product was asked to carry were over its own cap. 512 MB clears
# the observed masters with headroom; it is still a working cap, not a
# platform limit, and the Drive import (server side) is the road that
# actually carries files this size -- a browser upload of hundreds of
# MB dies on request limits long before this constant is consulted.
VIDEO_MAX_BYTES = 512 * 1024 * 1024
VIDEO_READ_CHUNK = 8 * 1024 * 1024
HTML_MAX_BYTES = 5 * 1024 * 1024

# Round 9: the ONE place that says which channels a creative kind can reach.
# The wizard renders from this; the push endpoints enforce it. An image
# never sees the YouTube route because it is not here, not because a screen
# hides it. HTML is stored and served from the library only for now: the
# platforms' HTML5 programs (Google Ads HTML5 bundles, Meta playables) are
# gated behind their own allowlists, and pretending otherwise would be a
# button that always fails.
CHANNELS_FOR = {"image": ("gads", "meta"),
                "video": ("youtube", "gads", "meta"),
                "html": ()}


def detect_kind(head: bytes) -> str:
    """What a creative IS, from its own first bytes. The browser's claimed
    type never decides."""
    if head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\xff\xd8\xff"):
        return "image"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video"
    probe = head[:512].lstrip().lower()
    if probe.startswith(b"<!doctype html") or b"<html" in probe:
        return "html"
    return ""


class _Replay:
    """A file-like that replays the sniffed head before the rest."""

    def __init__(self, head: bytes, file):
        self._head, self._file = head, file
        self.filename = getattr(file, "filename", "")

    def read(self, n=-1):
        if self._head:
            if n is None or n < 0 or n >= len(self._head):
                held, self._head = self._head, b""
                rest = self._file.read(-1 if n is None or n < 0
                                       else n - len(held))
                return held + (rest or b"")
            held, self._head = self._head[:n], self._head[n:]
            return held
        return self._file.read(n)
STALE_IN_PROGRESS_S = 600  # an attempt silent this long is treated as unknown

# Google's global constant catalogs change on the order of years. One process
# refreshes them daily; every account shares them because they are not
# account data.
_catalog_cache: dict = {}
_catalog_lock = threading.Lock()
CATALOG_TTL = 24 * 3600


class StudioDenied(Exception):
    """Raised into the route layer; carries the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status

# ---------------------------------------------------------------- bidding
#
# 2026-09-14 (Jefe): "in the campaign create you need to add maximize clicks,
# target impression share, cpc, and mcpc".
#
# Until now this file chose the strategy with a two branch conditional:
# maximizeConversions if the string matched, maximizeConversionValue for
# EVERYTHING ELSE. Adding an option to the picker without replacing that would
# have published campaigns bidding on something nobody chose, silently. So the
# strategies live in one registry, every caller compiles through it, and an
# unrecognised name raises instead of guessing.
#
# `needs_value` marks the strategies Google will only accept against recorded
# conversion value. `target` names the plan field carrying the number, and
# `ad_group_bid` names what an ad group under this strategy may override,
# which is what the New ad group panel reads.
BIDDING_STRATEGIES = {
    "MAXIMIZE_CONVERSIONS": {
        "label": "Maximize conversions",
        "blurb": "Spend the budget on as many conversions as it can get. No target.",
        "build": lambda plan: {"maximizeConversions": {}},
        "needs_value": False, "target": "", "ad_group_bid": "",
    },
    "TARGET_CPA": {
        "label": "Target CPA",
        "blurb": "Maximize conversions at an average cost you name.",
        "build": lambda plan: {"maximizeConversions": {
            "targetCpaMicros": str(_micros_field(plan, "targetCpa", "Target CPA"))}},
        "needs_value": False, "target": "targetCpa", "ad_group_bid": "targetCpa",
    },
    "MAXIMIZE_CONVERSION_VALUE": {
        "label": "Maximize conversion value",
        "blurb": "Spend the budget on as much conversion value as it can get.",
        "build": lambda plan: {"maximizeConversionValue": {}},
        "needs_value": True, "target": "", "ad_group_bid": "",
    },
    "TARGET_ROAS": {
        "label": "Target ROAS",
        "blurb": "Maximize conversion value at a return you name.",
        "build": lambda plan: {"maximizeConversionValue": {
            "targetRoas": _ratio_field(plan, "targetRoasPercent", "Target ROAS")}},
        "needs_value": True, "target": "targetRoasPercent", "ad_group_bid": "targetRoas",
    },
    "MAXIMIZE_CLICKS": {
        "label": "Maximize clicks",
        "blurb": "Spend the budget on as many clicks as it can get. An optional CPC ceiling caps any single click.",
        "build": lambda plan: {"targetSpend": (
            {"cpcBidCeilingMicros": str(_micros_field(plan, "cpcCeiling", "CPC ceiling"))}
            if plan.get("cpcCeiling") not in (None, "") else {})},
        "needs_value": False, "target": "cpcCeiling", "ad_group_bid": "cpcBid",
    },
    "TARGET_IMPRESSION_SHARE": {
        "label": "Target impression share",
        "blurb": "Bid to appear in a share of auctions at a position you name.",
        "build": lambda plan: {"targetImpressionShare": {
            "location": _impression_location(plan),
            "locationFractionMicros": str(_ratio_micros_field(
                plan, "impressionSharePercent", "Impression share")),
            **({"cpcBidCeilingMicros": str(_micros_field(plan, "cpcCeiling", "CPC ceiling"))}
               if plan.get("cpcCeiling") not in (None, "") else {})}},
        "needs_value": False, "target": "impressionSharePercent", "ad_group_bid": "cpcBid",
    },
    # Enhanced CPC is deliberately absent. Google sunset it for Search and
    # Display in March 2025, and the account proves it: an otherwise identical
    # campaign that validates under MANUAL_CPC is refused under
    # enhancedCpcEnabled with "The operation is not allowed for the given
    # context." Offering a strategy that can only ever fail is worse than not
    # offering it. Manual CPC is the surviving manual option.
    "MANUAL_CPC": {
        "label": "Manual CPC",
        "blurb": "You set the bid on each ad group and keyword. Google does not adjust it.",
        "build": lambda plan: {"manualCpc": {"enhancedCpcEnabled": False}},
        "needs_value": False, "target": "", "ad_group_bid": "cpcBid",
    },
}

IMPRESSION_LOCATIONS = {
    "ANYWHERE_ON_PAGE": "Anywhere on the results page",
    "TOP_OF_PAGE": "Top of the results page",
    "ABSOLUTE_TOP_OF_PAGE": "The very first result",
}


def _bid_number(plan, key, label):
    raw = str(plan.get(key) or "").strip().replace(",", "").replace("$", "")
    if not raw:
        raise StudioDenied(400, f"{label} is required for this bidding strategy.")
    try:
        value = float(raw)
    except ValueError:
        raise StudioDenied(400, f"Enter {label} as a plain number.") from None
    if value <= 0:
        raise StudioDenied(400, f"{label} must be greater than zero.")
    return value


def _micros_field(plan, key, label):
    return int(round(_bid_number(plan, key, label) * 1_000_000))


def _ratio_field(plan, key, label):
    """A percent the person typed, as the ratio Google wants. 400 -> 4.0."""
    return round(_bid_number(plan, key, label) / 100.0, 6)


def _ratio_micros_field(plan, key, label):
    """A percent as micros of a fraction. 65 -> 650000."""
    value = _bid_number(plan, key, label)
    if value > 100:
        raise StudioDenied(400, f"{label} cannot be more than 100 percent.")
    return int(round(value / 100.0 * 1_000_000))


def _impression_location(plan):
    where = str(plan.get("impressionLocation") or "TOP_OF_PAGE")
    if where not in IMPRESSION_LOCATIONS:
        raise StudioDenied(400, "Choose where on the page to target.")
    return where


def compile_bidding(campaign: dict) -> dict:
    """The campaign's bidding block, or a refusal. Never a silent default."""
    name = str(campaign.get("bidding") or "")
    spec = BIDDING_STRATEGIES.get(name)
    if not spec:
        raise StudioDenied(400, "Choose a bidding strategy September supports.")
    return spec["build"](campaign)




def _db():
    from src import store
    return store.db()


def _already_exists(exc: Exception) -> bool:
    from src import store
    return store.already_exists(exc)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"true", "yes", "y", "1"}


# Round 426 (section 8 follow up, decisions Oct 18 2026 section 6): the
# Manage campaign columns a Leads client does not see. A Revenue client, or
# one that never chose, sees every column as before.
LEADS_HIDDEN_COLUMNS = ("roas",)


def _leads_hidden_columns(client) -> tuple:
    try:
        import measurement_mode as _mm
    except ImportError:  # pragma: no cover
        from portal import measurement_mode as _mm
    mode = _mm.effective((client or {}).get("measurement_mode") if isinstance(client, dict) else None)
    return LEADS_HIDDEN_COLUMNS if mode == _mm.LEADS else ()


def _keep_hidden(new: list, old: list, hidden: tuple) -> list:
    """Round 429 (review T426-6): put back each hidden column the stored
    order had and the new order lacks, right after the column it followed
    (or first). Nothing changes for a client with no hidden columns."""
    out = list(new)
    for key in hidden:
        if key not in old or key in out:
            continue
        at = 0
        for prev in reversed(old[:old.index(key)]):
            if prev in out:
                at = out.index(prev) + 1
                break
        out.insert(at, key)
    return out


def _account_id(client: dict) -> str:
    return re.sub(r"\D", "", str(client.get("gads_customer_id") or ""))


def _search_groups(plan: dict) -> list:
    """The ad groups of a validated Search plan, in the shape the writer takes.

    Round 45: a Search plan carries `groups`, one ad group each with its own
    responsive search ad copy and keywords. Only the fields the writer builds
    from are passed on; the plan has already been validated."""
    out = []
    for g in plan.get("groups") or []:
        out.append({"name": g["name"], "headlines": g["headlines"],
                    "descriptions": g["descriptions"], "keywords": g["keywords"]})
    return out


def _gads_search(client: dict, query: str, timeout=(4, 12)) -> list:
    from src import accounts, auth, config
    # Round 130: a client that reads only some campaigns of its Google Ads
    # account does not read the account live from here; every live list
    # would show campaigns other clients read, beside a change it may not make.
    why = accounts.write_refusal(client, "gads")
    if why:
        raise StudioDenied(409, why)
    account = _account_id(client)
    url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
           f"/customers/{account}/googleAds:search")
    response = requests.post(url, headers=auth.google_ads_headers(client),
                             json={"query": query}, timeout=timeout)
    response.raise_for_status()
    body = response.json()
    # Round 553 (round 551 review note): only a whole answer counts, the way
    # create_readback.gads_search reads. Google leaves "results" out when
    # nothing matches; anything else that is not a list of rows is a failed
    # read, never "nothing there".
    if not isinstance(body, dict) or not isinstance(body.get("results", []), list):
        raise ValueError("The account answered the search with something "
                         "that is not a list of rows.")
    return body.get("results") or []


def _create_readback():
    """Round 553: the shared read back module (claims and lookups)."""
    try:
        import create_readback as _module
    except ImportError:  # pragma: no cover - package layout
        from portal import create_readback as _module
    return _module


def _said_to_person(slug: str, exc: Exception) -> str:
    """Round 772. The sentence a publish claim keeps for the person: the
    plain sentence the publish route answers with (studio_service.writer_refusal)
    when there is one, else the error's own text as before. When the two
    differ, the exact technical reason goes to the server log (never a token:
    the refusals carry switch names and Google's reasons, nothing else)."""
    technical = str(exc)[:800]
    try:
        try:
            import studio_service as _svc
        except ImportError:  # pragma: no cover - package layout
            from portal import studio_service as _svc
        answer = _svc.writer_refusal(exc)
    except Exception:  # noqa: BLE001 - review R772-6: the claim must still be recorded
        return technical
    if answer is None:
        return technical
    flat = " ".join(technical.split())
    if answer[0] != flat:
        import logging
        logging.getLogger(__name__).warning(
            "studio publish refused for %s (%s): %s", slug, type(exc).__name__, flat)
    return answer[0]


def _decode_image(data: bytes) -> tuple[str, int, int]:
    """Fully decode the bytes or refuse them. Returns (mime, width, height).

    Two passes on purpose: verify() walks the file's structure, then a fresh
    open + load decodes actual pixels. A polyglot or truncated file fails one
    of the two. Anything that is not a clean JPEG or PNG is refused, whatever
    its upload said about itself.
    """
    try:
        from PIL import Image
    except ImportError:
        raise StudioDenied(503, "Image checking is unavailable on this build; "
                                "the upload was not stored.") from None
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            fmt = (image.format or "").upper()
            width, height = image.size
    except StudioDenied:
        raise
    except Exception:
        raise StudioDenied(400, "That file did not decode as a valid image.") from None
    if fmt not in ("JPEG", "PNG"):
        raise StudioDenied(400, "Use JPEG or PNG images.")
    if not (0 < width <= MEDIA_MAX_DIMENSION and 0 < height <= MEDIA_MAX_DIMENSION):
        raise StudioDenied(400, f"Image dimensions must be at most {MEDIA_MAX_DIMENSION}px.")
    return ("image/jpeg" if fmt == "JPEG" else "image/png"), width, height


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")



def _studio_run_id(held: dict) -> str:
    """The run id a Studio publish writes on its write log rows (round 774:
    one place, so the approval record and the launch change carry the same)."""
    return f"studio-{str((held or {}).get('idempotency_key') or '')[:8]}"

def _lost_answers():
    """Round 808: the lost answers module (row_id names a settling row)."""
    try:
        import lost_answers as _module
    except ImportError:  # pragma: no cover - package layout
        from portal import lost_answers as _module
    return _module


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class StudioHost(_cm_host.HostServices):
    """Everything portal/studio_service.py's blueprint requires, plus the
    page context and audit snapshot the mount needs. Dependencies arrive as
    callables from app.py, so this module never imports the app.

    Round 783: it is also the host object the campaign management modules
    take (cm_host.HostServices): db, search, account_id, settings,
    write_log, read_write_log, google_headers, meta_token, write_refusal,
    since round 791 loop_from_manage and close_row, and since round 806
    studio, loop_origin, msads_change and the negative review members
    (inherited, not overridden here). Since round 845 also `client(slug)`, for
    campaign_management.build.accept. db and account_id go through this module's own _db and _account_id, so
    a test that patches those reaches the host members too."""

    def db(self):
        return _db()

    def account_id(self, client: dict) -> str:
        return _account_id(client)

    # Round 845 (campaign management survey, round 9, the host's side; decisions Nov 15 D1, D2):
    # the client door campaign_management.build.accept asks for. The app's own client read
    # (client_row: Firestore when it is the live control plane, a failed read answers None inside
    # a request), behind the build package's slug rule, so a malformed slug never reaches a read.
    # A copy is returned, so the entry cannot change the app's record; a record that names
    # another client is None. Read only.
    # Review R845 (for survey round 10 and any caller outside a request): outside a request a
    # Firestore failure falls back to the sheet row, which carries none of the scope keys
    # write_refusal reads (sample, gads_campaign_ids, gads_accounts). Before anything sends or a
    # worker calls the entry, refuse a record that did not come from Firestore when Firestore is
    # the live control plane, or have the send read Firestore again itself.
    _CLIENT_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

    def client(self, slug):
        if not isinstance(slug, str) or not self._CLIENT_SLUG.fullmatch(slug):
            return None
        row = self._client_row(slug)
        if not isinstance(row, dict):
            return None
        if row.get("client_slug") not in (None, slug):
            return None
        import copy
        return copy.deepcopy(row)

    def __init__(self, *, mark_author, mark_sign, client_row, client_doc,
                 crm_outcomes=None, can=None, gate=None):
        self._mark_author = mark_author
        self._mark_sign = mark_sign
        self._client_row = client_row
        self._client_doc = client_doc
        # Round 111: (slug, actor, start_iso, end_iso) -> (status, body) from
        # the collector's outcomes read. None leaves the CRM columns saying
        # the CRM is not connected here.
        self._crm_outcomes = crm_outcomes
        # Round 120: roles. `can(slug, cap)` returns the actor when their role
        # on the client carries the capability (access.py); `gate(slug)` is
        # the billing gate, which raises. Both optional so a test host that
        # predates roles keeps the single writer level.
        self._can = can
        self._gate = gate

    # ----------------------------------------------------------- identity
    # Round 120: the writes that change an ad account. Every other write in
    # the workspace (drafts, analyses, validations, saved views) needs the
    # analyst level; these need Manager or higher.
    ADS_WRITE_PATHS = ("/studio/manage-change", "/studio/conversion-action", "/studio/publish",
                       "/optimize/negative-apply", "/optimize/copy-apply", "/meta/manage/apply")

    def authorize(self, slug: str, write: bool = False, cap: str | None = None) -> str:
        actor = self._mark_author(slug)
        if not actor:
            raise StudioDenied(403, "Sign in with an account that has access to "
                                    "this client to open the studio.")
        from flask import g, has_request_context, request as _rq
        need = cap
        if need is None and write and has_request_context():
            need = "ads" if _rq.path.endswith(self.ADS_WRITE_PATHS) else None
        if need and self._can is not None and not self._can(slug, need):
            raise StudioDenied(403, "Changing the ad account needs Manager access or higher. "
                                    "Ask an admin of your agency." if need == "ads" else
                                    "Your role on this client does not include this.")
        if cap is None and need == "ads":
            # Round 130: the whole account fence, before anything is prepared.
            from src import accounts
            platform = "meta" if _rq.path.endswith("/meta/manage/apply") else "gads"
            if _rq.path.endswith("/studio/manage-change"):
                # Round 244: a Microsoft change is fenced on Microsoft's
                # account, never on Google's scope (msads_change and the
                # guards check it again per call).
                body = _rq.get_json(silent=True)
                if isinstance(body, dict) and body.get("platform") == "msads":
                    platform = "msads"
            why = accounts.write_refusal(self._client_row(slug) or {}, platform)
            if why:
                raise StudioDenied(409, why)
        if self._gate is not None:
            self._gate(slug)
        if has_request_context():
            g.studio_actor = actor
            g.studio_slug = slug
        return actor

    def verify_csrf(self, request) -> None:
        from flask import g
        actor = getattr(g, "studio_actor", "")
        slug = getattr(g, "studio_slug", "") or (request.view_args or {}).get("slug", "")
        expected = self._mark_sign(slug, actor) if actor else ""
        supplied = request.headers.get("X-CSRF-Token", "")
        import hmac as _hmac
        if not expected or not supplied or not _hmac.compare_digest(supplied, expected):
            raise StudioDenied(403, "The session token did not match. Reload "
                                    "the page and try again.")

    def csrf_token(self, slug: str, actor: str) -> str:
        return self._mark_sign(slug, actor)

    # ------------------------------------------------------------- drafts
    def _state_ref(self, slug: str, actor: str):
        return (_db().collection("clients").document(slug)
                .collection(STATE).document(actor.strip().lower()))

    def load_draft(self, slug: str, actor: str):
        snap = self._state_ref(slug, actor).get()
        if not snap.exists:
            return None
        raw = (snap.to_dict() or {}).get("state_json") or ""
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def save_draft(self, slug: str, actor: str, state: dict) -> None:
        if not isinstance(state, dict) or not isinstance(state.get("draft"), dict) \
                or not isinstance(state.get("queue"), list):
            raise StudioDenied(400, "The saved workspace shape was not recognized.")
        draft = state["draft"]
        revision = draft.get("revision")
        if type(revision) is not int or revision < 0:
            raise StudioDenied(400, "The draft revision was not recognized.")
        raw = json.dumps(state, separators=(",", ":"))
        if len(raw.encode("utf-8")) > STATE_MAX_BYTES:
            raise StudioDenied(413, "The draft is too large to save. Remove "
                                    "pasted material that is not campaign copy.")
        ref = self._state_ref(slug, actor)
        snap = ref.get()
        if snap.exists:
            held = snap.to_dict() or {}
            if (held.get("draft_id") == draft.get("id")
                    and type(held.get("revision")) is int
                    and held["revision"] > revision):
                raise StudioDenied(409, "Another window saved a newer revision "
                                        "of this draft. Reload before editing.")
        ref.set({"state_json": raw, "draft_id": str(draft.get("id") or ""),
                 "revision": revision, "actor": actor, "saved_at": time.time()})

    # -------------------------------------------------------------- media
    def _media_col(self, slug: str):
        return _db().collection("clients").document(slug).collection(MEDIA)

    def list_media(self, slug: str, actor: str) -> list:
        out = []
        for snap in self._media_col(slug).limit(MEDIA_MAX_COUNT).stream():
            meta = snap.to_dict() or {}
            out.append(self._asset_view(slug, snap.id, meta))
        return out

    def _asset_view(self, slug: str, asset_id: str, meta: dict) -> dict:
        view = {"id": asset_id,
                "name": meta.get("name") or asset_id,
                "mime": meta.get("mime"), "bytes": meta.get("bytes"),
                "width": meta.get("width"), "height": meta.get("height"),
                "role": meta.get("role"),
                "url": f"/c/{slug}/studio/media/{asset_id}/file"}
        if meta.get("resource_name"):
            view["resourceName"] = meta["resource_name"]
        return view

    def save_media(self, slug: str, actor: str, file, role: str) -> dict:
        if role not in ROLES:
            raise StudioDenied(400, "Choose a role for the image.")
        data = file.read(MEDIA_MAX_BYTES + 1)
        if not data:
            raise StudioDenied(400, "The upload was empty.")
        if len(data) > MEDIA_MAX_BYTES:
            raise StudioDenied(413, "Images can be up to 5,120 KB.")
        mime, width, height = _decode_image(data)
        client = self._client_row(slug) or {}
        customer_id = _account_id(client)
        name = re.sub(r"[^\w .()\-]", "", str(getattr(file, "filename", "") or "image"))[:80] or "image"
        asset_id = secrets.token_hex(16)
        digest = hashlib.sha256(data).hexdigest()
        col = self._media_col(slug)
        chunks = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)]
        doc = col.document(asset_id)
        for index, chunk in enumerate(chunks):
            doc.collection("chunks").document(f"{index:03d}").set({"b": chunk})
        doc.set({"name": name, "mime": mime, "bytes": len(data),
                 "width": width, "height": height, "role": role,
                 "sha256": digest, "customer_id": customer_id,
                 "client_slug": slug, "chunks": len(chunks),
                 "created_by": actor, "created_at": time.time()})
        return self._asset_view(slug, asset_id, {
            "name": name, "mime": mime, "bytes": len(data), "width": width,
            "height": height, "role": role})

    # Round 103 (Jefe: "in the pmax builder i can select an image and edit it
    # so it fits the ratio"). Google's own builder crops on the spot; this
    # product's studio card has promised "upload and crop" since round 7 and
    # the live PMax builder never did it -- it only reported the wrong ratio
    # and stopped. The old google-studio.js had a canvas crop, but it needed
    # the file still in the browser, so it could never touch a library asset.
    #
    # Server side, from the stored original, so any asset in the library can
    # be cropped at any time. Centered, because an automatic crop that
    # invents a subject is worse than one whose rule is obvious; the new
    # image is a NEW library asset and the original is untouched, so a bad
    # crop is discarded rather than recovered.
    CROP_RATIOS = {
        "MARKETING_IMAGE": (1.91, "1.91:1", 600, 314),
        "SQUARE_MARKETING_IMAGE": (1.0, "1:1", 300, 300),
        "PORTRAIT_MARKETING_IMAGE": (0.8, "4:5", 480, 600),
        "LOGO": (1.0, "1:1", 128, 128),
        "LANDSCAPE_LOGO": (4.0, "4:1", 512, 128),
    }

    def crop_media(self, slug: str, actor: str, asset_id: str,
                   target: str) -> dict:
        """One centered crop of a stored image to a role's ratio, saved as a
        new library asset. Refuses when the source cannot yield the role's
        minimum pixels, because upscaling to satisfy a validator ships a
        blurry ad that passes."""
        spec = self.CROP_RATIOS.get(str(target or "").upper())
        if not spec:
            raise StudioDenied(400, "Unknown crop target "
                                    f"{str(target)[:40]!r}.")
        ratio, shape, min_w, min_h = spec
        found = self.media_bytes(slug, asset_id)
        if not found:
            raise StudioDenied(404, "That image is not in the library.")
        meta, data = found
        try:
            from PIL import Image
        except ImportError:
            raise StudioDenied(503, "Image processing is unavailable on "
                                    "this build.") from None
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            sw, sh = im.size
            # The largest centered rectangle of this ratio that fits.
            w, h = sw, int(round(sw / ratio))
            if h > sh:
                h, w = sh, int(round(sh * ratio))
            if w < min_w or h < min_h:
                raise StudioDenied(
                    422, f"A {shape} crop of this image would be {w}x{h}, "
                         f"under Google's {min_w}x{min_h} minimum for that "
                         f"role. Crop from a larger original; nothing was "
                         f"upscaled.")
            left, top = (sw - w) // 2, (sh - h) // 2
            out = im.convert("RGB").crop((left, top, left + w, top + h))
            buf = io.BytesIO()
            out.save(buf, format="PNG", optimize=True)
        blob = buf.getvalue()
        if len(blob) > MEDIA_MAX_BYTES:
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=88, optimize=True)
            blob = buf.getvalue()
            if len(blob) > MEDIA_MAX_BYTES:
                raise StudioDenied(413, "The crop is larger than the 5,120 KB "
                                        "library limit.")
        base = re.sub(r"\.[^.]+$", "", str(meta.get("name") or "image"))
        ext = "png" if blob[:4] == b"\x89PNG" else "jpg"
        name = base + " " + shape.replace(":", "x") + "." + ext

        class _Mem:
            def __init__(self, b, n):
                self._b, self.filename = b, n
                self._done = False
            def read(self, n=-1):
                if self._done:
                    return b""
                self._done = True
                return self._b

        # save_media only accepts the roles it can publish; the crop's own
        # role is recorded on the new asset by the caller's target.
        role = target if target in ROLES else "MARKETING_IMAGE"
        saved = self.save_media(slug, actor, _Mem(blob, name), role)
        self._media_col(slug).document(saved["id"]).set(
            {"crop_of": str(asset_id), "crop_shape": shape,
             "crop_target": target}, merge=True)
        saved["croppedFrom"] = {"id": str(asset_id),
                                "name": meta.get("name"),
                                "size": f"{sw}x{sh}"}
        saved["shape"] = shape
        saved["target"] = target
        return saved

    def remove_media(self, slug: str, actor: str, asset_id: str) -> None:
        # Removes September's library copy only. An asset already created in
        # the client's Google account stays there: campaigns may reference it,
        # and deleting shared account material is not a library action.
        doc = self._media_col(slug).document(str(asset_id))
        for chunk in doc.collection("chunks").stream():
            chunk.reference.delete()
        doc.delete()

    def library_rows(self, slug: str) -> list:
        """The library with each asset's per channel state, for the
        Creative library page's server rendered table."""
        rows = []
        for snap in self._media_col(slug).limit(MEDIA_MAX_COUNT).stream():
            meta = snap.to_dict() or {}
            rows.append({"id": snap.id, "name": meta.get("name") or snap.id,
                         "width": meta.get("width"), "height": meta.get("height"),
                         "google": meta.get("resource_name") or "",
                         "meta": meta.get("meta_image_hash") or ""})
        return rows

    def push_to_meta(self, slug: str, actor: str, asset_id: str) -> dict:
        """Send one library image to the client's Meta ad account, through
        the guarded writer (round 7). The image lands in the ACCOUNT
        LIBRARY and serves nothing by itself; permission is Meta's answer,
        surfaced in plain words when it refuses."""
        from src.write import meta_assets
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        if not str(client.get("meta_ad_account_id") or "").strip():
            raise StudioDenied(409, "No Meta ad account is connected for "
                                    "this client.")
        held = self.media_bytes(slug, asset_id)
        if held is None:
            raise StudioDenied(404, "That image is not in the library.")
        meta, data = held
        out = meta_assets.upload_image(
            client, data, meta.get("name") or asset_id,
            run_id=f"library-{str(asset_id)[:8]}", actor=actor, dry_run=False)
        if out.get("hash"):
            try:
                self._media_col(slug).document(str(asset_id)).set(
                    {"meta_image_hash": out["hash"]}, merge=True)
            except Exception:  # noqa: BLE001 - the upload stands either way
                pass
        cached = " (already in the account from an earlier push)" \
            if out.get("cached") else ""
        return {"status": out["status"], "hash": out.get("hash", ""),
                "message": f"In the Meta account library{cached}. It serves "
                           "nothing until a person builds an ad with it."}

    def media_bytes(self, slug: str, asset_id: str):
        """(meta, bytes) for the preview route and the publisher, or None."""
        doc = self._media_col(slug).document(str(asset_id))
        snap = doc.get()
        if not snap.exists:
            return None
        meta = snap.to_dict() or {}
        pieces = {c.id: (c.to_dict() or {}).get("b") for c in doc.collection("chunks").stream()}
        data = b"".join(bytes(pieces[k]) for k in sorted(pieces) if pieces.get(k) is not None)
        if len(data) != int(meta.get("bytes") or -1):
            return None
        return meta, data

    # -------------------------------------------------------------- video
    def _videos_col(self, slug: str):
        return _db().collection("clients").document(slug).collection(VIDEOS)

    @staticmethod
    def _bucket():
        from src import config
        if not config.STUDIO_BUCKET:
            raise StudioDenied(503, "Video storage is not provisioned for "
                                    "this deployment yet; run the deploy "
                                    "script to create the bucket.")
        from google.cloud import storage
        return storage.Client(project=config.GCP_PROJECT).bucket(config.STUDIO_BUCKET)

    def save_video(self, slug: str, actor: str, file) -> dict:
        """Stream one video into Cloud Storage: hashed, size capped, and
        container sniffed from its own bytes (an MP4 or MOV declares 'ftyp';
        the browser's claimed type is never trusted). Round 8."""
        first = file.read(12)
        if len(first) < 12 or first[4:8] != b"ftyp":
            raise StudioDenied(400, "That file did not read as an MP4 or "
                                    "MOV video.")
        bucket = self._bucket()
        video_id = secrets.token_hex(16)
        blob = bucket.blob(f"{slug}/videos/{video_id}")
        digest = hashlib.sha256(first)
        total = len(first)
        name = re.sub(r"[^\w .()\-]", "", str(getattr(file, "filename", "") or "video"))[:80] or "video"
        try:
            with blob.open("wb") as out:
                out.write(first)
                while True:
                    chunk = file.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > VIDEO_MAX_BYTES:
                        raise StudioDenied(413, "Videos can be up to 512 MB "
                                                "here for now.")
                    digest.update(chunk)
                    out.write(chunk)
        except StudioDenied:
            try:
                blob.delete()
            except Exception:  # noqa: BLE001 - a partial is cleaned best effort
                pass
            raise
        client = self._client_row(slug) or {}
        self._videos_col(slug).document(video_id).set({
            "name": name, "bytes": total, "sha256": digest.hexdigest(),
            "gcs": blob.name, "client_slug": slug,
            "customer_id": _account_id(client),
            "created_by": actor, "created_at": time.time()})
        return {"id": video_id, "name": name, "bytes": total}

    def import_drive(self, slug: str, actor: str, link: str) -> dict:
        """Round 102 (Jefe): pull creative straight from a Google Drive link,
        SERVER side. The client's team already delivers finished ads as a
        Drive folder on an Asana task; the browser cannot fetch those bytes
        (Google's download hosts answer no cross origin request), and asking
        an operator to download and re-upload gigabytes by hand is the
        workflow this product exists to delete.

        Access is the registry sheet pattern: the folder is shared with the
        service account, read only. No password, no OAuth consent, and the
        refusal below names the exact address to share with, because "403"
        is not an instruction.

        A folder imports every video inside it, one level of subfolders
        deep, capped; a file link imports that file. Images ride along when
        present. Everything funnels through save_creative, so the byte
        sniffing, size caps and audit trail are the same as a hand upload.
        """
        import requests as _rq

        from src import auth as _auth

        m = re.search(r"(?:folders/|/d/|[?&]id=)([\w-]{20,})", str(link or ""))
        ident = m.group(1) if m else str(link or "").strip()
        if not re.fullmatch(r"[\w-]{20,}", ident or ""):
            raise StudioDenied(400, "That does not read as a Google Drive "
                                    "link or file id.")
        token = _auth.sa_drive_token()
        H = {"Authorization": f"Bearer {token}"}
        API = "https://www.googleapis.com/drive/v3/files"

        def _meta(fid):
            r = _rq.get(f"{API}/{fid}", timeout=30, headers=H,
                        params={"fields": "id,name,mimeType,size",
                                "supportsAllDrives": "true"})
            if r.status_code in (403, 404):
                # Round 102e: an unshared folder and a token without the
                # Drive scope both answer 403. One sentence for both is a
                # lie half the time, so Drive's own reason rides along.
                try:
                    why = str((r.json().get("error") or {}).get("message") or "")[:160]
                except Exception:  # noqa: BLE001
                    why = ""
                raise StudioDenied(
                    403, "Drive did not let the reporting service read that "
                         f"({r.status_code}{': ' + why if why else ''}). "
                         f"If it says notFound or insufficient permission, "
                         f"share the folder with {_auth.sa_email()} as a "
                         "viewer, then run this again. That is a share, not "
                         "a sign in.")
            r.raise_for_status()
            return r.json()

        def _children(fid):
            r = _rq.get(API, timeout=30, headers=H, params={
                "q": f"'{fid}' in parents and trashed = false",
                "fields": "files(id,name,mimeType,size)", "pageSize": "100",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true"})
            r.raise_for_status()
            return r.json().get("files") or []

        FOLDER = "application/vnd.google-apps.folder"
        root = _meta(ident)
        wanted, skipped = [], []
        if root.get("mimeType") == FOLDER:
            for child in _children(ident):
                if child.get("mimeType") == FOLDER:
                    for grand in _children(child["id"]):
                        if grand.get("mimeType") == FOLDER:
                            skipped.append(f"{grand.get('name')} (folder "
                                           "deeper than two levels)")
                        else:
                            wanted.append(grand)
                else:
                    wanted.append(child)
        else:
            wanted.append(root)
        media = [f for f in wanted
                 if str(f.get("mimeType") or "").split("/")[0]
                 in ("video", "image")]
        skipped += [f"{f.get('name')} ({f.get('mimeType')})" for f in wanted
                    if f not in media]
        if not media:
            raise StudioDenied(400, "Nothing importable there: no video or "
                                    "image files in what that link reaches.")
        media = media[:12]  # one Cloud Run request; more is a second run

        class _Stream:
            """requests body as the file-like save_creative expects."""
            def __init__(self, resp, name):
                self._it = resp.iter_content(1024 * 1024)
                self._buf = b""
                self.filename = name
            def read(self, n=-1):
                while n < 0 or len(self._buf) < n:
                    try:
                        self._buf += next(self._it)
                    except StopIteration:
                        break
                if n < 0:
                    out, self._buf = self._buf, b""
                else:
                    out, self._buf = self._buf[:n], self._buf[n:]
                return out

        imported = []
        for f in media:
            r = _rq.get(f"{API}/{f['id']}", timeout=300, headers=H,
                        params={"alt": "media", "supportsAllDrives": "true"},
                        stream=True)
            if r.status_code != 200:
                skipped.append(f"{f.get('name')} (download answered "
                               f"{r.status_code})")
                continue
            try:
                saved = self.save_creative(slug, actor,
                                           _Stream(r, f.get("name") or "file"))
                imported.append({"name": f.get("name"), "kind": saved.get("kind"),
                                 "id": saved.get("id"), "bytes": saved.get("bytes")})
            except StudioDenied as exc:
                skipped.append(f"{f.get('name')} ({exc})")
            finally:
                r.close()
        return {"source": root.get("name"), "imported": imported,
                "skipped": skipped,
                "message": f"Imported {len(imported)} of {len(media)} from "
                           f"{root.get('name')}."
                           + (f" Skipped: {'; '.join(skipped[:6])}" if skipped else "")}

    def save_creative(self, slug: str, actor: str, file) -> dict:
        """One door for any creative (round 9): sniff the kind from the
        bytes, dispatch to the right store, answer with the kind and the
        channels that kind can reach. The wizard builds its whole flow
        from this answer."""
        head = file.read(512)
        kind = detect_kind(head)
        replay = _Replay(head, file)
        if kind == "image":
            # Default role from the image's own shape; the studio library
            # can re-crop and re-role afterwards.
            saved = self.save_media(slug, actor, replay,
                                    self._role_for(head, replay))
            return {"kind": "image", "id": saved["id"], "name": saved["name"],
                    "bytes": saved["bytes"],
                    "channels": list(CHANNELS_FOR["image"])}
        if kind == "video":
            saved = self.save_video(slug, actor, replay)
            return {"kind": "video", **saved,
                    "channels": list(CHANNELS_FOR["video"])}
        if kind == "html":
            saved = self.save_html(slug, actor, replay)
            return {"kind": "html", **saved, "channels": []}
        raise StudioDenied(400, "That file did not read as an image (JPEG "
                                "or PNG), a video (MP4 or MOV) or an HTML "
                                "document.")

    def _role_for(self, head: bytes, replay) -> str:
        """A starting role from the image's aspect; save_media decodes and
        judges the real bytes afterwards. Wide is a marketing image,
        everything else starts square."""
        try:
            import io as _io

            from PIL import Image
            whole = replay.read(MEDIA_MAX_BYTES + 1)
            replay._head, replay._file = whole, _io.BytesIO(b"")  # noqa: SLF001
            with Image.open(_io.BytesIO(whole)) as im:
                width, height = im.size
            ratio = (width / height) if height else 1.0
            if ratio >= 3.5:
                return "LANDSCAPE_LOGO"
            if ratio >= 1.5:
                return "MARKETING_IMAGE"
            if ratio <= 0.9:
                return "PORTRAIT_MARKETING_IMAGE"
            return "SQUARE_MARKETING_IMAGE"
        except Exception:  # noqa: BLE001 - save_media will refuse properly
            return "SQUARE_MARKETING_IMAGE"

    def save_html(self, slug: str, actor: str, file) -> dict:
        """An HTML creative, stored whole in the bucket. Library only for
        now (CHANNELS_FOR says so and why)."""
        data = file.read(HTML_MAX_BYTES + 1)
        if len(data) > HTML_MAX_BYTES:
            raise StudioDenied(413, "HTML creative can be up to 5 MB here.")
        bucket = self._bucket()
        html_id = secrets.token_hex(16)
        blob = bucket.blob(f"{slug}/html/{html_id}")
        with blob.open("wb") as out:
            out.write(data)
        name = re.sub(r"[^\w .()\-]", "", str(getattr(file, "filename", "") or "creative"))[:80] or "creative"
        self._db_col_html(slug).document(html_id).set({
            "name": name, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "gcs": blob.name,
            "client_slug": slug, "created_by": actor,
            "created_at": time.time()})
        return {"id": html_id, "name": name, "bytes": len(data)}

    def _db_col_html(self, slug: str):
        return _db().collection("clients").document(slug).collection(HTMLS)

    def html_rows(self, slug: str) -> list:
        rows = []
        for snap in self._db_col_html(slug).limit(MEDIA_MAX_COUNT).stream():
            meta = snap.to_dict() or {}
            rows.append({"id": snap.id, "name": meta.get("name") or snap.id,
                         "bytes": int(meta.get("bytes") or 0)})
        return rows

    def push_image(self, slug: str, actor: str, asset_id: str,
                   channel: str) -> dict:
        """Round 9: one image push door with a channel argument. Meta is
        the round 7 path; Google Ads creates the account image asset
        through the same guarded writer publishing uses."""
        if channel == "meta":
            return self.push_to_meta(slug, actor, asset_id)
        if channel != "gads":
            raise StudioDenied(400, "Unknown channel for an image.")
        from src.write import gads_assets
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        held = self.media_bytes(slug, asset_id)
        if held is None:
            raise StudioDenied(404, "That image is not in the library.")
        meta, data = held
        out = gads_assets.ensure_image_assets(
            client, [{"data": data, "name": meta.get("name") or asset_id}],
            run_id=f"library-{str(asset_id)[:8]}", actor=actor, dry_run=False)
        digest = hashlib.sha256(data).hexdigest()
        resource = (out.get("assets") or {}).get(digest, "")
        if resource:
            try:
                self._media_col(slug).document(str(asset_id)).set(
                    {"resource_name": resource}, merge=True)
            except Exception:  # noqa: BLE001
                pass
        return {"status": out["status"], "id": resource,
                "message": "An image asset in the Ads account now holds it. "
                           "It serves nothing until a person builds with it."}

    def video_rows(self, slug: str) -> list:
        rows = []
        for snap in self._videos_col(slug).limit(MEDIA_MAX_COUNT).stream():
            meta = snap.to_dict() or {}
            rows.append({"id": snap.id, "name": meta.get("name") or snap.id,
                         "bytes": int(meta.get("bytes") or 0),
                         "youtube": meta.get("youtube_id") or "",
                         "gads": meta.get("gads_asset") or "",
                         "meta": meta.get("meta_video_id") or ""})
        return rows

    def _video_reader(self, gcs_name: str):
        blob = self._bucket().blob(gcs_name)
        with blob.open("rb") as handle:
            while True:
                chunk = handle.read(VIDEO_READ_CHUNK)
                if not chunk:
                    return
                yield chunk

    def push_video(self, slug: str, actor: str, video_id: str,
                   channel: str) -> dict:
        """Send one library video to a channel, through the guarded
        writers. YouTube is the carrier for Google Ads: the Ads asset step
        requires the YouTube step, because Google Ads has no direct video
        file ingestion (its own asset library uploads to a linked channel
        under the hood)."""
        from src.write import gads_assets, meta_assets, video_channels
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        snap = self._videos_col(slug).document(str(video_id)).get()
        if not snap.exists:
            raise StudioDenied(404, "That video is not in the library.")
        held = snap.to_dict() or {}
        run_id = f"library-{str(video_id)[:8]}"
        doc = self._videos_col(slug).document(str(video_id))

        if channel == "youtube":
            out = video_channels.upload_video(
                client, self._video_reader(held["gcs"]),
                size=int(held.get("bytes") or 0),
                digest=held.get("sha256") or "", name=held.get("name") or "",
                run_id=run_id, actor=actor, dry_run=False)
            if out.get("video_id"):
                doc.set({"youtube_id": out["video_id"]}, merge=True)
            return {"status": out["status"], "id": out.get("video_id", ""),
                    "message": "Unlisted on the connected channel. It serves "
                               "nothing by itself; create the Google Ads "
                               "asset next."}
        if channel == "gads":
            if not held.get("youtube_id"):
                raise StudioDenied(409, "Google Ads references YouTube "
                                        "videos; send this one to the "
                                        "connected channel first.")
            out = gads_assets.ensure_video_assets(
                client, [{"youtube_id": held["youtube_id"],
                          "name": held.get("name") or ""}],
                run_id=run_id, actor=actor, dry_run=False)
            resource = (out.get("assets") or {}).get(held["youtube_id"], "")
            if resource:
                doc.set({"gads_asset": resource}, merge=True)
            return {"status": out["status"], "id": resource,
                    "message": "A video asset in the Ads account now "
                               "references it. It serves nothing until a "
                               "person builds with it."}
        if channel == "meta":
            out = meta_assets.upload_video(
                client, self._video_reader(held["gcs"]),
                size=int(held.get("bytes") or 0),
                digest=held.get("sha256") or "", name=held.get("name") or "",
                run_id=run_id, actor=actor, dry_run=False)
            if out.get("video_id"):
                doc.set({"meta_video_id": out["video_id"]}, merge=True)
            return {"status": out["status"], "id": out.get("video_id", ""),
                    "message": "In the Meta account library. It serves "
                               "nothing until a person builds an ad with it."}
        raise StudioDenied(400, "Unknown channel.")

    # ------------------------------------------------------------- context
    def _catalogs(self, client: dict) -> tuple[list, list]:
        with _catalog_lock:
            held = _catalog_cache.get("v1")
            if held and time.time() - held["at"] < CATALOG_TTL:
                return held["locations"], held["languages"]
        rows = _gads_search(client, (
            "SELECT geo_target_constant.id, geo_target_constant.name, "
            "geo_target_constant.target_type FROM geo_target_constant "
            "WHERE geo_target_constant.country_code = 'US' "
            "AND geo_target_constant.target_type IN ('Country', 'State') "
            "AND geo_target_constant.status = 'ENABLED' LIMIT 100"))
        locations = []
        for row in rows:
            geo = row.get("geoTargetConstant") or {}
            if not geo.get("id"):
                continue
            label = geo.get("name") or str(geo["id"])
            if geo.get("targetType") == "Country":
                locations.insert(0, {"id": f"geoTargetConstants/{geo['id']}", "label": label})
            else:
                locations.append({"id": f"geoTargetConstants/{geo['id']}", "label": label})
        head, tail = locations[:1], sorted(locations[1:], key=lambda x: x["label"])
        locations = head + tail
        rows = _gads_search(client, (
            "SELECT language_constant.id, language_constant.name "
            "FROM language_constant WHERE language_constant.targetable = true "
            "LIMIT 60"))
        languages = sorted(
            ({"id": f"languageConstants/{(r.get('languageConstant') or {}).get('id')}",
              "label": (r.get("languageConstant") or {}).get("name") or ""}
             for r in rows if (r.get("languageConstant") or {}).get("id")),
            key=lambda x: (x["label"] != "English", x["label"]))
        with _catalog_lock:
            _catalog_cache["v1"] = {"at": time.time(), "locations": locations,
                                    "languages": languages}
        return locations, languages

    def _text_assets(self, client: dict, customer_id: str, slug: str) -> dict:
        """The account's saved TEXT assets, so a Search field can reuse an
        approved line instead of retyping it. Read through the Search host's
        own authorized search, like its other catalogs. A failed read is
        unavailable with its cause, never an empty picker standing in for a
        failure; a text asset with no text is skipped, not offered blank.
        Round 46."""
        try:
            rows = _gads_search(client, (
                "SELECT asset.resource_name, asset.id, asset.name, "
                "asset.type, asset.text_asset.text FROM asset "
                "WHERE asset.type = 'TEXT' LIMIT 500"))
        except Exception as exc:  # noqa: BLE001 - the cause belongs on the screen
            return {"state": "unavailable", "items": [],
                    "error": f"Saved text assets could not be read. {type(exc).__name__}"}
        items, seen = [], set()
        for row in rows:
            a = row.get("asset") or {}
            text = str((a.get("textAsset") or {}).get("text") or "").strip()
            if not text or not a.get("id") or text in seen:
                continue
            seen.add(text)
            items.append({"id": str(a["id"]),
                          "resourceName": a.get("resourceName") or "",
                          "text": text, "name": a.get("name") or text,
                          "clientSlug": slug, "customerId": customer_id})
        return {"state": "complete", "items": items}

    def _goals(self, client: dict) -> list:
        """Enabled conversion actions with an honest `primary` flag.

        Round 6b, from Codex's review: whether Google actually bids toward an
        action is TWO facts, not one. The (category, origin) customer goal
        must be biddable AND the action's own primary_for_goal must hold; a
        secondary action inside a biddable category is reporting only, and
        calling it primary here would let a reviewer approve a campaign that
        optimizes toward something else entirely.
        """
        actions = _gads_search(client, (
            "SELECT conversion_action.id, conversion_action.name, "
            "conversion_action.resource_name, conversion_action.status, "
            "conversion_action.category, conversion_action.origin, "
            "conversion_action.primary_for_goal, "
            "conversion_action.value_settings.default_value "
            "FROM conversion_action "
            "WHERE conversion_action.status = 'ENABLED' LIMIT 200"))
        # 2026-09-14 (Jefe): "at times the tROAS bidding strategy wasn't
        # allowed to be selected even though the purchase conversion action has
        # revenue coming into it."
        #
        # He was right, and the gate was asking the wrong question. It read
        # value_settings.default_value, which is the FALLBACK used when a
        # conversion arrives carrying no value of its own. A purchase action
        # doing the right thing, sending transaction specific revenue with
        # every event, has no default value set. So the healthiest possible
        # revenue tracking read as "no value" and value bidding was refused.
        #
        # What actually answers the question is whether the action has recorded
        # any conversion value, which is a metric over a window, not a setting.
        # Either signal counts. A read that fails leaves this empty rather than
        # claiming no value: an unavailable read must not disable a strategy.
        recorded = self._recorded_conversion_value(client)
        biddable = {(g.get("category"), g.get("origin")): g.get("biddable")
                    for g in self._standard_goals(client)}
        goals = []
        for row in actions:
            action = row.get("conversionAction") or {}
            if not action.get("id"):
                continue
            value = ((action.get("valueSettings") or {}).get("defaultValue") or 0)
            has_recorded = str(action["id"]) in recorded
            goals.append({"id": str(action["id"]),
                          "label": action.get("name") or str(action["id"]),
                          "resourceName": action.get("resourceName") or "",
                          "enabled": action.get("status") == "ENABLED",
                          "hasValue": float(value or 0) > 0 or has_recorded,
                          "valueSource": ("recorded" if has_recorded
                                          else "default" if float(value or 0) > 0
                                          else ""),
                          "category": action.get("category"),
                          "origin": action.get("origin"),
                          # Round 47: `primary` is the account-primary flag the
                          # conversion selector reads for its account-default
                          # mode. A biddable (category, origin) AND the action's
                          # own primary_for_goal.
                          "primary": (biddable.get((action.get("category"),
                                                    action.get("origin")), False)
                                      and bool(action.get("primaryForGoal")))})
        return goals

    def _recorded_conversion_value(self, client: dict) -> set:
        """Conversion action ids that have actually recorded value recently.

        A settings field says what Google would use if a conversion arrived
        empty. This says what the account has really been paid. Thirty days is
        long enough to cover a slow seller and short enough that an action
        retired months ago does not keep a strategy alive on history.

        A failed read returns the empty set, which only ever removes a signal;
        the default value test still stands on its own, so an unavailable read
        can never be the reason a strategy is refused.
        """
        try:
            rows = _gads_search(client, (
                "SELECT conversion_action.id, metrics.all_conversions_value "
                "FROM conversion_action "
                "WHERE segments.date DURING LAST_30_DAYS"))
        except Exception:  # noqa: BLE001 - never let this disable a strategy
            return set()
        out = set()
        for row in rows or []:
            ident = (row.get("conversionAction") or {}).get("id")
            try:
                value = float((row.get("metrics") or {}).get("allConversionsValue") or 0)
            except (TypeError, ValueError):
                value = 0.0
            if ident and value > 0:
                out.add(str(ident))
        return out

    def _standard_goals(self, client: dict) -> list:
        """The account's standard conversion goals, each with its biddability.
        Round 47: the Search conversion selector needs these to disable the
        account's standard goals when a campaign pins a specific set of
        actions, exactly as Performance Max does."""
        rows = _gads_search(client, (
            "SELECT customer_conversion_goal.category, "
            "customer_conversion_goal.origin, customer_conversion_goal.biddable "
            "FROM customer_conversion_goal LIMIT 100"))
        out = []
        for g in rows:
            goal = g.get("customerConversionGoal") or {}
            if goal.get("category") and goal.get("origin"):
                out.append({"category": goal["category"], "origin": goal["origin"],
                            "biddable": bool(goal.get("biddable"))})
        return out

    def manage_view(self, slug: str, actor: str, view: str,
                    payload: dict) -> dict:
        """One Manage campaign view, read live. Round 50 (Jefe): the picker's
        data doors (Campaign view, Ad group view, Keywords, Search Terms,
        Assets, Audience, Negative keyword lists) all run through the
        manage_campaign registry, so every one gets the same engine: chosen
        columns in the chosen order, validated numeric drill-down scopes,
        and a failed read that names its cause instead of standing empty."""
        try:
            import manage_campaign as mc
        except ImportError:  # pragma: no cover
            from portal import manage_campaign as mc
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        payload = dict(payload or {})
        # Round 146: the table's dates come from the one date control (a
        # preset id, or "custom" with startDate and endDate) or, from a page
        # older than it, one of Google's names. Resolved once, here, into what
        # every read below takes: Google's own name, or an explicit window on
        # the account's date.
        payload["dateRange"] = self._resolve_range(client, mc, payload)
        out = self._manage_view_read(slug, actor, view, payload, client, mc)
        if isinstance(out, dict):
            out["dateRange"] = payload["dateRange"]
            # The dates for the control's button, once a read answered: the
            # comparison has already read the account's date by then (kept an
            # hour), so this asks Google nothing more; a refused read asks
            # nothing at all.
            out["window"] = (self._window_dates(client, mc, payload["dateRange"])
                             if out.get("state") in ("complete", "partial") else None)
        return out

    def _resolve_range(self, client, mc, payload):
        try:
            return mc.resolve_range(payload.get("dateRange") or "30", lambda: self._account_today(client),
                                    str(payload.get("startDate") or ""), str(payload.get("endDate") or ""))
        except mc.ManageError as exc:
            raise StudioDenied(400, str(exc))
        except StudioDenied:
            raise
        except Exception as exc:  # noqa: BLE001 - the account's date could not be read
            raise StudioDenied(502, "The account did not report its own date, so this range cannot be dated. "
                                    "Choose Yesterday, Last 7, 14 or 30 days or Last month, which Google dates itself. "
                                    + self._read_error(exc))

    def _window_dates(self, client, mc, date_range):
        """{"start", "end"} the table covers, for the date control's button;
        None when the account's date cannot be read (the button then names
        the range without its dates)."""
        window = mc.explicit_window(date_range)
        if window:
            return {"start": window[0].isoformat(), "end": window[1].isoformat()}
        try:
            try:
                import crm_join as _cj
            except ImportError:  # pragma: no cover
                from portal import crm_join as _cj
            start, end = _cj.window(date_range, self._account_today(client))
            return {"start": start, "end": end}
        except Exception:  # noqa: BLE001 - the dates are an enhancement on the button
            return None

    def _manage_view_read(self, slug, actor, view, payload, client, mc):
        keys = payload.get("columns")
        if not isinstance(keys, list) or not keys:
            keys = None
        try:
            if keys is None:
                keys = mc.default_columns(view)
            keys = mc.with_standard(view, keys)  # round 127: Why it moved on every view
            # Round 426: a saved order or filter naming it is read without it,
            # so a Leads client's table never shows it (the saved order is kept).
            drop = _leads_hidden_columns(client)
            keys = [k for k in keys if k not in drop]
            query, keys, columns, note, option = mc._mwr.prepare(
                mc, view, keys, scope=payload.get("scope") or {},
                chips=payload.get("chips") or None,
                date_range=str(payload.get("dateRange") or "LAST_30_DAYS"),
                customer_id=_account_id(client), segment=payload.get("segment") or "none", status=payload.get("status") or "ACTIVE")
        except mc.ManageError as exc:
            raise StudioDenied(400, str(exc))
        try:
            results = _gads_search(client, query, timeout=(4, 20))
        except Exception as exc:  # noqa: BLE001 - a failed read names its cause
            # Round 57 (Jefe): the competitive metrics are not offered on every
            # resource, and Google refuses the whole query when one of them is
            # not available there rather than dropping that column. Losing the
            # entire view over an unavailable column is the wrong trade, so the
            # read is tried once more without them and says exactly which
            # columns Google would not return. It never silently substitutes a
            # zero for a number the account did not give us.
            dropped = [k for k in keys if k in mc.COMPETITIVE_KEYS]
            if not dropped:
                return {"state": "unavailable", "rows": [], "columns": columns,
                        "note": note, "error": self._read_error(exc)}
            kept = [k for k in keys if k not in mc.COMPETITIVE_KEYS]
            if not kept:
                return {"state": "unavailable", "rows": [], "columns": columns,
                        "note": note, "error": self._read_error(exc)}
            try:
                retry_query, retry_keys, retry_columns, retry_note, retry_option = \
                    mc._mwr.prepare(
                        mc, view, kept, scope=payload.get("scope") or {},
                        chips=payload.get("chips") or None,
                        date_range=str(payload.get("dateRange") or "LAST_30_DAYS"),
                        customer_id=_account_id(client),
                        segment=payload.get("segment") or "none",
                        status=payload.get("status") or "ACTIVE")
                retry_results = _gads_search(client, retry_query, timeout=(4, 20))
            except Exception:  # noqa: BLE001 - report the original refusal
                return {"state": "unavailable", "rows": [], "columns": columns,
                        "note": note, "error": self._read_error(exc)}
            labels = {c[0]: c[1] for c in mc.VIEWS[view]["columns"]}
            refused = ", ".join(labels.get(k, k) for k in dropped)
            retry_rows = mc._mwr.normalize(mc, view, retry_results, kept, retry_option)
            comparison = self._prior_period(client, mc, view, retry_query, kept,
                                            retry_option, payload, retry_rows)
            mc.finish_why(retry_rows, comparison)
            crm_note = self._crm_join(slug, actor, client, mc, view, retry_rows,
                                      retry_keys, payload, retry_option)
            if crm_note:
                retry_note = (retry_note + " " if retry_note else "") + crm_note
            return {"state": "partial", "columns": retry_columns,
                    "note": (retry_note + " " if retry_note else "")
                            + "Google does not offer these columns on this view, "
                              "so the rest of the read is shown without them: "
                            + refused + ".",
                    "droppedColumns": dropped,
                    "error": self._read_error(exc),
                    "comparison": comparison,
                    "rows": retry_rows}
        rows = mc._mwr.normalize(mc, view, results, keys, option)
        comparison = self._prior_period(client, mc, view, query, keys, option, payload, rows)
        mc.finish_why(rows, comparison)
        if view == "searchterms" and "brand" in (keys or []):
            mc.brand_check(rows, self._brand_terms(slug))
        crm_note = self._crm_join(slug, actor, client, mc, view, rows, keys, payload, option)
        if crm_note:
            note = ((note + " ") if note else "") + crm_note
        # 2026-09-14, from the audit: the search terms view returned exactly
        # 1000 rows against its own 1000 row limit, and nothing in the
        # response said so. Capped at 1000 of 1000 and capped at 1000 of
        # 40,000 are different facts, and on a search terms report that
        # difference decides whether the list can be read as complete.
        #
        # Google does not say how many rows it held back, so neither does
        # this: it reports that the cap was reached and what the cap is,
        # which is everything that is actually known.
        limit = int(mc.VIEWS[view].get("limit") or 0)
        capped = bool(limit) and len(results or []) >= limit
        if capped:
            note = ((note + " ") if note else "") + (
                f"This read stopped at September's {limit:,} row limit, so "
                "the account may hold more that are not shown. Narrow it with "
                "a filter, a shorter date range or a campaign scope to see the "
                "rest. Google does not report how many were held back.")
        return {"state": "complete", "columns": columns, "note": note,
                "capped": capped, "rowLimit": limit,
                "comparison": comparison,
                "rows": rows}

    _clock_cache: dict = {}

    def _account_today(self, client: dict) -> str:
        """The account's own date, from its reported timezone. One small
        read, kept for an hour per account, because the manage table asks
        on every load. Raises on anything short of a real timezone: the
        server's date can be a day out from the account's, and a comparison
        a day out is a comparison of the wrong days."""
        import time as _time
        from zoneinfo import ZoneInfo
        account = _account_id(client)
        held = self._clock_cache.get(account)
        if held and _time.time() - held[0] < 3600:
            zone = held[1]
        else:
            rows = _gads_search(client, "SELECT customer.time_zone FROM customer LIMIT 1",
                                timeout=(4, 12))
            zone = ((rows[0].get("customer") or {}) if rows else {}).get("timeZone") or ""
            if not zone:
                raise StudioDenied(502, "The account did not report its timezone.")
            self._clock_cache[account] = (_time.time(), zone)
        return dt.datetime.now(ZoneInfo(zone)).date().isoformat()

    def _prior_period(self, client, mc, view, query, keys, option, payload, rows) -> dict:
        """Round 109 (Jefe): the vs prior line under every metric, the way
        the Meta workspace shows it. The same read, over the window before the
        one on screen, matched row for row by the same identity the table
        uses. Round 69 declined two windows per load for a panel nobody had
        opened; this is the table itself asking, so the second read is what
        the table shows.

        Never blank: when there is nothing to compare against, the reply says
        why (a partial range, no account date, a refused read), and the rows
        are exactly what the single read returned."""
        if not mc.VIEWS[view].get("dated"):
            return {"state": "none", "reason": "This view carries no dated metrics."}
        metrics = mc.metric_keys(view, keys)
        if not metrics:
            return {"state": "none", "reason": "No metric columns are chosen."}
        date_range = str(payload.get("dateRange") or "LAST_30_DAYS")
        try:
            today = self._account_today(client)
            current, previous, equal = mc.comparison_windows(date_range, today)
            prior_query = mc.previous_period_query(query, date_range, previous)
        except (mc.ManageError, StudioDenied) as exc:
            return {"state": "unavailable", "reason": str(exc)}
        except Exception as exc:  # noqa: BLE001 - the clock read failed, named
            return {"state": "unavailable", "reason": self._read_error(exc)}
        try:
            prior_results = _gads_search(client, prior_query, timeout=(4, 20))
        except Exception as exc:  # noqa: BLE001 - a failed read names its cause
            return {"state": "unavailable", "reason": "The window before could not be read: "
                                                      + self._read_error(exc)}
        prior_rows = mc._mwr.normalize(mc, view, prior_results, keys, option)
        by_key = {r.get("rowKey"): r for r in prior_rows}
        matched = 0
        for r in rows:
            was = by_key.get(r.get("rowKey"))
            if was is None:
                continue
            matched += 1
            r["previous"] = {k: was.get(k) for k in metrics}
        return {"state": "complete", "current": current, "previous": previous,
                "equalLength": equal, "metrics": metrics,
                "matched": matched, "priorRows": len(prior_rows)}

    def reach_evidence(self, slug: str, actor: str, payload: dict) -> dict:
        """Reach and competition evidence for one inspected row.

        Round 69. On demand rather than with the table: two windows per view on
        every table load would double the Manage read for a panel nobody has
        opened. One row, when a person asks.

        The authorized account comes from the client row on the server. The
        browser supplies which row it is looking at and nothing else, so it
        cannot ask this to read an account it was not given.
        """
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        try:
            import reach_evidence as _re
        except ImportError:  # pragma: no cover - package import path
            from portal import reach_evidence as _re
        view = str((payload or {}).get("view") or "")
        row = (payload or {}).get("row") or {}
        if not isinstance(row, dict):
            raise StudioDenied(400, "A row is required.")
        customer_id = _account_id(client)
        if not customer_id:
            raise StudioDenied(409, "This client has no Google Ads account id.")
        base = self.context(slug, actor)
        # Round 146: the table's range as the table read it (the page sends
        # back the dateRange its read answered with); a preset id from the one
        # date control is resolved the same way the table resolves it.
        chosen = str((payload or {}).get("dateRange") or "")
        if chosen:
            try:
                import manage_campaign as _mc
            except ImportError:  # pragma: no cover
                from portal import manage_campaign as _mc
            try:
                chosen = _mc.resolve_range(chosen, lambda: self._account_today(client),
                                           str((payload or {}).get("startDate") or ""),
                                           str((payload or {}).get("endDate") or ""))
            except Exception as exc:  # noqa: BLE001 - said, never a guessed window
                return {"state": "unavailable", "error": str(exc)}
        try:
            evidence = _re.build(
                lambda query: _gads_search(client, query, timeout=(4, 20)),
                view=view,
                # Only the two ids travel from the browser, and both are
                # checked against what Google returns. A quality score or a
                # business context version arriving from the page would be the
                # page supplying the evidence it is about to be shown.
                row={"id": str(row.get("id") or ""),
                     "adGroupId": str(row.get("adGroupId") or "")},
                customer_id=customer_id,
                # An account date that came from the server clock is not the
                # account's date. A comparison run on it can be a day out, so
                # it is refused by passing the absence rather than the guess.
                account_today=(base.get("accountToday") or ""
                               if base.get("accountTodaySource") == "account"
                               else ""),
                date_range=chosen or None,
                # A keyword's history is the one timeline worth reading here,
                # and it is a separate read so a failure costs the history
                # rather than the comparison.
                history_days=90 if view == "keywords" else 0,
                context=self._business_context(slug))
        except _re.EvidenceUnavailable as exc:
            return {"state": "unavailable", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - a refusal names its reason
            # reach_diagnosis raises ComparisonRefused for anything it will not
            # compare, and that reason is written for a person to act on.
            return {"state": "unavailable", "error": str(exc)}
        return {"state": "complete", "evidence": evidence}

    def _crm_join(self, slug, actor, client, mc, view, rows, keys, payload, option) -> str:
        """Round 111: the CRM outcome columns on the campaign view. A failed
        or missing read fills the chosen cells with the reason; it never
        costs the table."""
        if view != "campaigns" or not any(k in mc.CRM_KEYS for k in (keys or [])):
            return ""
        try:
            import crm_join as _cj
        except ImportError:  # pragma: no cover
            from portal import crm_join as _cj
        model = str((payload or {}).get("crmModel") or "first")
        if option:
            return _cj.attach(rows, {}, segmented=True)
        if self._crm_outcomes is None:
            return _cj.attach(rows, {"state": "unavailable",
                                     "reason": "The CRM is not connected to this workspace."})
        try:
            start, end = _cj.window(str(payload.get("dateRange") or "LAST_30_DAYS"),
                                    self._account_today(client))
            code, body = self._crm_outcomes(slug, actor, start, end)
        except Exception as exc:  # noqa: BLE001 - the reason goes in the cells
            return _cj.attach(rows, {"state": "unavailable",
                                     "reason": "The CRM read failed: " + self._read_error(exc)})
        if code != 200:
            return _cj.attach(rows, {"state": "unavailable",
                                     "reason": f"The CRM read answered {code}."})
        pipeline = ((client.get("report_config") or {}).get("pipeline")
                    or ((self._client_doc(slug) or {}).get("report_config") or {}).get("pipeline") or {})
        # Round 112 (Codex R03): names are resolved against every campaign in
        # the account (removed ones included), not against the rows this
        # status filter happened to return.
        catalog = None
        try:
            got = _gads_search(client, "SELECT campaign.id, campaign.name FROM campaign", timeout=(4, 20))
            catalog = [{"id": str((g.get("campaign") or {}).get("id") or ""),
                        "name": (g.get("campaign") or {}).get("name") or ""} for g in got]
        except Exception:  # noqa: BLE001 - the note says names were checked in this table only
            catalog = None
        return _cj.attach(rows, _cj.campaign_counts(body, pipeline, "google", model), catalog=catalog,
                          population="in this table")

    def _brand_terms(self, slug: str) -> list:
        """Brand terms from the business profile (optimization_business_context,
        round 111). Unreadable means none, and the column says to add them."""
        try:
            import optimization_context as _oc
        except ImportError:  # pragma: no cover
            from portal import optimization_context as _oc
        try:
            held = _oc.read(_db(), slug) or {}
        except Exception:  # noqa: BLE001
            return []
        return _oc.lines(((held.get("context") or {}).get("brand_terms")))

    def _business_context(self, slug: str) -> dict:
        """The client's business context, from server storage, or none.

        Round 69, from Codex's second review: the version stamp came from the
        browser, and the ordinary interface never sent one at all, so every
        diagnosis either had no context or had a version nobody had checked.
        A context is only stamped verified when it was read from here.
        """
        try:
            snap = _db().collection("client_business_context").document(slug).get()
        except Exception:  # noqa: BLE001 - unreadable context is absent context
            return {}
        held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
        if not held.get("version"):
            # Round 111: nothing has ever written client_business_context, so
            # every reach diagnosis ran without the context the operator saved.
            # The business context people actually save lives here.
            try:
                snap2 = _db().collection("optimization_business_context").document(slug).get()
                held2 = (snap2.to_dict() or {}) if getattr(snap2, "exists", False) else {}
            except Exception:  # noqa: BLE001
                held2 = {}
            if not held2.get("version"):
                return {}
            return {"version": held2["version"], "serverVerified": True,
                    "fields": held2.get("context") or {},
                    "updatedAt": held2.get("saved_at") or ""}
        return {"version": held["version"], "serverVerified": True,
                "fields": held.get("fields") or {},
                "updatedAt": held.get("updated_at") or ""}

    def manage_meta(self, slug: str, actor: str) -> dict:
        """Everything the manage page needs to draw itself: the available
        columns per view (with their groups so the picker can show accordions),
        each view's default set, the saved column order for this person, any
        named column sets they saved, formats per column, and the asset chips.
        """
        try:
            import manage_campaign as mc
        except ImportError:  # pragma: no cover
            from portal import manage_campaign as mc
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        held = self._read_manage_prefs(slug, actor)
        # Round 426 (section 8 follow up): a Leads client is offered no
        # Conv. value / cost column (Meta's twin is round 414). The saved order
        # is kept as saved; "hidden" tells the page to leave those keys out.
        drop = _leads_hidden_columns(client)
        out = {
            "views": {v: {"available": [c for c in mc.available_columns(v) if c["key"] not in drop],
                          "default": [k for k in mc.default_columns(v) if k not in drop],
                          "standard": [k for k in mc.standard_columns(v) if k not in drop],
                          "leadKey": mc.VIEWS[v]["lead"][0],
                          "leadLabel": mc.VIEWS[v]["lead"][1],
                          "note": mc.VIEWS[v].get("note", "")}
                      for v in mc.VIEWS},
            "segments": {v: mc._mwr.segment_options(v) for v in mc.VIEWS},
            "saved": held.get("columns") or {},
            "version": held.get("version", 0),
            "sets": held.get("sets") or {},
            # The kind travels too: a role filter cannot be answered by the
            # library view, so the page has to know which is which rather
            # than offering a control that compiles to a refusal.
            "chips": [{"key": k, "label": lbl, "kind": kind}
                      for k, lbl, kind, _v in mc.ASSET_CHIPS],
            "formats": {c["key"]: mc.cell_format(c["key"])
                        for v in mc.VIEWS for c in mc.available_columns(v) if c["key"] not in drop},
            "ga4Note": mc.GA4_UNAVAILABLE,
        }
        if drop:
            out["hidden"] = list(drop)
        return out

    def _read_manage_prefs(self, slug: str, actor: str) -> dict:
        try:
            snap = _db().collection(MANAGE_PREFS).document(
                f"{slug}:{actor}").get()
            return (snap.to_dict() or {}) if snap.exists else {}
        except Exception as exc:
            raise StudioDenied(503, "Saved columns could not be read. Reload before saving changes.") from exc

    def _write_manage_prefs(self, slug: str, actor: str, held: dict) -> None:
        ref = _db().collection(MANAGE_PREFS).document(f"{slug}:{actor}")
        snap = ref.get()
        previous = snap.to_dict() or {} if snap.exists else {}
        expected = held.get("ifVersion")
        if expected is None or expected != previous.get("version", 0):
            raise StudioDenied(409, "Saved columns changed in another tab. Reload to get the latest sets; your current selection has not been saved.")
        value = {
            "slug": slug, "actor": actor,
            "columns": held.get("columns") or {},
            "sets": held.get("sets") or {},
            "saved_at": time.time(), "version": expected + 1}
        try:
            if snap.exists:
                ref.update(value, option=_db().write_option(last_update_time=snap.update_time))
            else:
                ref.create(value)
        except Exception as exc:
            raise StudioDenied(409, "Saved columns changed or could not be saved. Reload before retrying.") from exc

    def save_manage_columns(self, slug: str, actor: str, view: str,
                            keys, save_as: str | None = None,
                            delete_set: str = "", if_version=None) -> dict:
        """Save the operator's default column order for one view, or save a
        named column set they can click to reapply later, or delete one.
        Round 51 (Jefe): named sets are the Google-style saved column presets,
        kept per client per person. Validated against the registry, so a saved
        order can never smuggle a field into a query."""
        try:
            import manage_campaign as mc
        except ImportError:  # pragma: no cover
            from portal import manage_campaign as mc
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        try:
            if view not in mc.VIEWS:
                raise mc.ManageError(f"Unknown view {view!r}.")
            cleaned = mc.clean_columns(view, keys or []) if keys is not None else []
        except mc.ManageError as exc:
            raise StudioDenied(400, str(exc))
        held = self._read_manage_prefs(slug, actor)
        if type(if_version) is not int or if_version != held.get('version', 0):
            raise StudioDenied(409, 'Reload saved column sets before saving.')
        columns = held.get("columns") or {}
        sets = held.get("sets") or {}
        view_sets = list(sets.get(view) or [])
        if delete_set:
            view_sets = [s for s in view_sets if s.get("name") != delete_set]
            sets[view] = view_sets
            self._write_manage_prefs(slug, actor,
                                     {"columns": columns, "sets": sets, "ifVersion": if_version})
            return {"deleted": True, "view": view, "name": delete_set,
                    "sets": view_sets, "version": if_version + 1}
        if save_as is not None:
            name = str(save_as).strip()
            if not name or len(name) > 80:
                raise StudioDenied(400,
                                   "Name a column set with 1 to 80 characters.")
            # Round 429 (review T426-6): a Leads client is not shown the
            # hidden columns, so a set saved again under its name keeps them.
            before = next((s.get("columns") or [] for s in view_sets if s.get("name") == name), [])
            cleaned = _keep_hidden(cleaned, before, _leads_hidden_columns(client))
            view_sets = [s for s in view_sets if s.get("name") != name]
            view_sets.append({"name": name, "columns": cleaned})
            view_sets.sort(key=lambda s: s.get("name", "").lower())
            sets[view] = view_sets
            self._write_manage_prefs(slug, actor,
                                     {"columns": columns, "sets": sets, "ifVersion": if_version})
            return {"saved": True, "view": view, "name": name,
                    "columns": cleaned, "sets": view_sets, "version": if_version + 1}
        # Round 429 (review T426-6): the page never shows a Leads client its
        # hidden columns, so saving the order keeps them where they were and
        # switching the client back to Revenue brings them back.
        if cleaned:  # review T429-1: an empty save (the standard columns) stays empty
            cleaned = _keep_hidden(cleaned, columns.get(view) or [], _leads_hidden_columns(client))
        columns[view] = cleaned
        self._write_manage_prefs(slug, actor,
                                 {"columns": columns, "sets": sets, "ifVersion": if_version})
        return {"saved": True, "view": view, "columns": cleaned, "version": if_version + 1}

    @staticmethod
    def _read_error(exc) -> str:
        """Google's own words for why a read failed, trimmed, never a bare
        stack. The Assets and Keywords views show this instead of an empty
        table so a failed read never reads as an empty account."""
        # 2026-09-14 (Jefe): this used to return the raw response body, so a
        # refused change printed the whole GoogleAdsFailure object into the
        # panel, envelope and all. Making the error speak was round 62's fix;
        # this is the half that makes it speak English. _google_message already
        # pulls Google's own sentence out of the envelope, which is the round
        # 5o doctrine applied to the write path instead of the connect card.
        text = ""
        resp = getattr(exc, "response", None)
        if resp is not None:
            try:
                text = resp.text
            except Exception:  # noqa: BLE001
                text = ""
        if text:
            return _google_message(text) or "The account read did not complete."
        return str(exc)[:600] or "The account read did not complete."

    def create_conversion_action(self, slug: str, actor: str,
                                 payload: dict) -> dict:
        """Round 48 (Jefe): create a conversion action from inside the builder.

        Two phases, same shape as the campaign publish path. A validateOnly
        send is the release gate, run every time; the real create runs only
        when the caller confirms AND both write switches are on. On success
        the refreshed goal list comes back so the conversion selector can show
        the new action immediately, with no reload.
        """
        from src import config
        from src.write import conversion_actions

        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        if not re.fullmatch(r"\d{10}", _account_id(client)):
            raise StudioDenied(409, "Connect the client's Google Ads account "
                                    "first.")

        payload = payload or {}
        try:
            view_through_days = int(payload.get("viewThroughDays") or 30)
        except (TypeError, ValueError, OverflowError) as exc:
            raise StudioDenied(400, "View-through days must be a whole "
                                    "number.") from exc
        kwargs = dict(
            name=payload.get("name"),
            action_type=payload.get("type"),
            category=payload.get("category") or "DEFAULT",
            counting_type=payload.get("countingType") or "ONE_PER_CLICK",
            view_through_days=view_through_days,
        )
        # A value is optional. Only pass it through when the operator entered
        # one, so an empty field never sends a zero default value that would
        # tell Google every conversion is worth nothing.
        raw_value = str(payload.get("defaultValue") or "").strip()
        if raw_value:
            kwargs["default_value"] = raw_value
            kwargs["always_use_default"] = bool(payload.get("alwaysUseDefault"))

        run_id = f"convaction-{secrets.token_urlsafe(6)}"
        try:
            conversion_actions.create(
                client, run_id=run_id, actor=actor,
                dry_run=False, validate_only=True, **kwargs)
        except conversion_actions.ConversionActionError as exc:
            # Both a local field refusal and a Google validateOnly rejection
            # land here. Neither wrote anything.
            return {"ok": False, "stage": "validate", "message": str(exc)}

        if not bool(payload.get("confirm")):
            return {"ok": True, "stage": "validated", "message": (
                "Google validated this conversion action. Nothing was created. "
                "Confirm to create it.")}

        if not config.WRITE_ENABLED:
            return {"ok": False, "stage": "blocked", "message": (
                "Google validated it, but creating is switched off service "
                "wide while the write path is in its review week.")}
        if not _truthy(client.get("write_enabled")):
            return {"ok": False, "stage": "blocked", "message": (
                "Google validated it, but this client is not opted into "
                "writing. Reporting access never grants write access.")}

        try:
            result = conversion_actions.create(
                client, run_id=run_id, actor=actor,
                dry_run=False, validate_only=False, **kwargs)
        except conversion_actions.ConversionActionUnknown as exc:
            # Round 813: the answer was lost; the action may exist, so the stage says so.
            return {"ok": False, "stage": "unknown", "message": str(exc)}
        except conversion_actions.ConversionActionError as exc:
            return {"ok": False, "stage": "create", "message": str(exc)}

        names = result.get("resource_names") or []
        return {"ok": True, "stage": "created",
                "resourceName": names[0] if names else "",
                "message": f"Created conversion action \"{kwargs['name']}\".",
                "goals": self._goals(client)}

    @staticmethod
    def _account_seed(customer_id: str, currency: str, goals) -> str:
        """A digest of the account facts an approval rests on: the account,
        its currency, and each goal WITH its primacy. Computed the same way at
        validation and at publish, from that moment's reads, so drift between
        the two is a comparison, not a hope. Round 47 dropped the budget
        ceiling from the seed with the ceiling itself."""
        seed = _canonical({"customer": customer_id, "currency": currency,
                           "goals": sorted([g["id"], bool(g.get("primary"))]
                                           for g in goals)})
        return hashlib.sha256(seed).hexdigest()

    def context(self, slug: str, actor: str) -> dict:
        from src import config
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        customer_id = _account_id(client)
        if not re.fullmatch(r"\d{10}", customer_id):
            raise StudioDenied(409, "Connect the client's Google Ads account "
                                    "before opening the studio.")
        rows = _gads_search(client, (
            "SELECT customer.currency_code, customer.time_zone, "
            "customer.descriptive_name FROM customer LIMIT 1"))
        customer = (rows[0].get("customer") or {}) if rows else {}
        currency = customer.get("currencyCode") or ""
        timezone = customer.get("timeZone") or ""
        if not currency or not timezone:
            raise StudioDenied(502, "The account did not report its currency "
                                    "and timezone; try again shortly.")
        try:
            from zoneinfo import ZoneInfo
            account_today = dt.datetime.now(ZoneInfo(timezone)).date().isoformat()
            account_today_source = "account"
        except Exception:  # noqa: BLE001 - an unknown zone must not hide the studio
            # 2026-09-14, from Codex: the studio still opens on the server's
            # date, because refusing to render a builder over a timezone name
            # helps nobody. But anything that CLAIMS to use the account's date
            # has to know this happened, so the fallback is recorded rather
            # than blended in. The reach comparison refuses on it.
            account_today = dt.date.today().isoformat()
            account_today_source = "server"
        goals = self._goals(client)
        locations, languages = self._catalogs(client)
        assets = {}
        for snap in self._media_col(slug).limit(MEDIA_MAX_COUNT).stream():
            meta = snap.to_dict() or {}
            assets[snap.id] = {"clientSlug": meta.get("client_slug"),
                               "customerId": meta.get("customer_id"),
                               "width": meta.get("width"),
                               "height": meta.get("height"),
                               "mime": meta.get("mime"),
                               "bytes": meta.get("bytes"),
                               "sha256": meta.get("sha256"),
                               "resourceName": meta.get("resource_name")}
        # Round 47: publishing is gated by the service switch and the client's
        # own write_enabled, no budget ceiling. The real protections are the
        # created-paused rule, Google's validateOnly, and an explicit approval.
        writes_on = config.WRITE_ENABLED and _truthy(client.get("write_enabled"))
        return {
            "slug": slug, "customerId": customer_id, "currency": currency,
            "accountCurrency": currency, "timezone": timezone,
            "accountToday": account_today,
            "accountTodaySource": account_today_source,
            # The revision carries goal PRIMACY too (round 6b): a goal demoted
            # to secondary between mount and validate is a stale context, not
            # a detail.
            "contextRevision": self._account_seed(customer_id, currency, goals)[:12],
            "goals": goals, "standardGoals": self._standard_goals(client),
            "locations": locations, "languages": languages,
            "supportedCampaignTypes": ["SEARCH", "PERFORMANCE_MAX"],
            "assets": assets,
            "textAssets": self._text_assets(client, customer_id, slug),
            "label": str(client.get("client_name") or slug),
            "accountLabel": f"Google Ads {customer_id[:3]}-{customer_id[3:6]}-{customer_id[6:]}",
            "writesEnabled": bool(writes_on),
            "accountName": customer.get("descriptiveName") or "",
        }

    @staticmethod
    def _search_conversion_args(plan: dict, goals: list, standard_goals: list) -> dict:
        """Resolve the Search plan's conversion selection into writer kwargs.
        ACCOUNT_DEFAULT writes nothing; SELECTED_ACTIONS pins the chosen
        actions' resource names and hands over the account standard goals so
        the writer can switch them off. Round 47."""
        camp = plan["campaign"]
        mode = camp.get("goalMode") or "ACCOUNT_DEFAULT"
        if mode != "SELECTED_ACTIONS":
            return {"goal_mode": "ACCOUNT_DEFAULT"}
        by_id = {g["id"]: g for g in (goals or [])}
        resources = [by_id[i]["resourceName"] for i in (camp.get("conversionActionIds") or [])
                     if by_id.get(i) and by_id[i].get("resourceName")]
        return {"goal_mode": "SELECTED_ACTIONS",
                "conversion_actions": resources,
                "standard_goals": [{"category": s["category"], "origin": s["origin"]}
                                   for s in (standard_goals or [])]}

    # -------------------------------------------------- validate + approve
    def _plan_operations(self, client: dict, plan: dict, media: dict | None,
                         account_today: str = "", goals=None, standard_goals=None):
        """The server-side operation build for a validated plan.

        media maps asset id -> raw bytes for PMax inline validation, or maps
        asset id -> Google resource name (str) for publication. Returns
        (operations, budget_micros). account_today lets "start today" travel
        as no start date at all: the API's datetime start would otherwise
        point at midnight already behind us, and Google's default -- start
        now -- is exactly what a today start of a paused campaign means.
        """
        from src.write import pmax, search
        campaign = plan["campaign"]
        group = plan.get("group") or {}
        customer_id = _account_id(client)
        budget = int(campaign["budgetMicros"])
        budget_type = campaign.get("budgetType") or "DAILY"
        bidding = compile_bidding(campaign)
        start = campaign["startDate"]
        # A start of today travels as no start date (Google's default is now),
        # but a total campaign budget requires an explicit start and end, so
        # its dates are kept as chosen.
        if budget_type != "TOTAL" and account_today and start <= account_today:
            start = ""
        common = {"budget_micros": budget, "final_url": campaign["finalUrl"],
                  "bidding": bidding, "start_date": start,
                  "end_date": campaign.get("endDate") or "",
                  "language_id": campaign["languageId"]}
        _locs = campaign.get("locations") or []
        if campaign["type"] == "SEARCH":
            conv = self._search_conversion_args(
                plan, goals if goals is not None else self._goals(client),
                standard_goals if standard_goals is not None else self._standard_goals(client))
            ops = search.build_operations(
                customer_id, name=campaign["name"],
                budget_type=budget_type,
                groups=_search_groups(plan),
                negative_keywords=campaign.get("negativeKeywords") or [],
                locations=_locs,
                excluded_locations=campaign.get("excludedLocations") or [],
                geo_target_type=campaign.get("geoTargetType") or "PRESENCE",
                proximities=campaign.get("proximities") or [], **conv, **common)
            return ops, budget
        # Legacy v1 Performance Max path (new PMax runs through the v2
        # builder): it takes a single location id.
        common["location_id"] = _locs[0] if _locs else ""
        image_ops: list[dict] = []
        fields: dict[str, list] = {}
        # Round 120: an asset in a white label agency's client account is
        # named for the agency, never for us.
        from src import branding as _branding
        maker = _branding.for_client(client)
        temp = -500
        for asset in group.get("assets") or []:
            supplied = (media or {}).get(asset["id"])
            if supplied is None:
                raise StudioDenied(409, "A selected image is missing from the "
                                        "library. Reopen the creative step.")
            if isinstance(supplied, str):
                resource = supplied
            else:
                resource = f"customers/{customer_id}/assets/{temp}"
                image_ops.append({"assetOperation": {"create": {
                    "resourceName": resource,
                    "name": _branding.named(maker, f"{str(asset.get('name') or '')[:40]} "
                                                   f"{hashlib.sha256(supplied).hexdigest()[:8]}"),
                    "imageAsset": {"data": base64.b64encode(supplied).decode("ascii")},
                }}})
                temp -= 1
            fields.setdefault(asset["role"], []).append(resource)
        assets = {"HEADLINE": group["headlines"],
                  "DESCRIPTION": group["descriptions"],
                  "LONG_HEADLINE": group["longHeadlines"],
                  "BUSINESS_NAME": [group["businessName"]],
                  **fields}
        ops = pmax.build_operations(
            customer_id, name=campaign["name"], assets=assets,
            url_expansion_opt_out=not campaign.get("urlExpansion"),
            search_themes=group.get("searchThemes") or [], **common)
        return image_ops + ops, budget

    def prepare_and_validate(self, slug: str, actor: str, plan: dict,
                             context: dict) -> dict:
        from src import auth, config
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        # Round 47: the campaign optimizes toward the account's primary goals
        # (account default) or a chosen set of conversion actions. The review
        # states exactly which, because an approval of "optimizes toward X"
        # that is silently something else is not an informed approval.
        camp = plan["campaign"]
        mode = camp.get("goalMode") or "ACCOUNT_DEFAULT"
        if mode == "SELECTED_ACTIONS":
            by_id = {g["id"]: g for g in context["goals"]}
            chosen = [by_id.get(i) for i in camp.get("conversionActionIds") or []]
            if not chosen or any(g is None for g in chosen):
                return {"ready": False, "message": (
                    "A selected conversion action is no longer in the account. "
                    "Validate again and review.")}
            labels = [g["label"] for g in chosen]
            shown = ", ".join(labels[:6]) + (
                f" and {len(labels) - 6} more" if len(labels) > 6 else "")
            inherit_note = (f" It will optimize toward the {len(labels)} "
                            f"conversion action(s) you selected: {shown}.")
        else:
            primaries = [g["label"] for g in context["goals"] if g.get("primary")]
            if not primaries:
                return {"ready": False, "message": (
                    "This account has no primary conversion goals. Select "
                    "specific conversion actions instead.")}
            shown = ", ".join(primaries[:6]) + (
                f" and {len(primaries) - 6} more" if len(primaries) > 6 else "")
            inherit_note = (f" It will optimize toward the account's primary "
                            f"goals: {shown}.")

        media: dict[str, bytes] = {}
        digests: dict[str, str] = {}
        total = 0
        for asset in (plan.get("group") or {}).get("assets") or []:
            held = self.media_bytes(slug, asset["id"])
            if held is None:
                return {"ready": False, "message": (
                    "A selected image could not be read back whole from the "
                    "library. Remove and re-add it.")}
            meta, data = held
            media[asset["id"]] = data
            digests[asset["id"]] = meta.get("sha256") or hashlib.sha256(data).hexdigest()
            total += len(data)
        if total > VALIDATE_MAX_IMAGE_BYTES:
            return {"ready": False, "message": (
                "The selected images exceed 20 MB together. Trim the "
                "selection before validating.")}

        operations, budget = self._plan_operations(
            client, plan, media, account_today=context.get("accountToday") or "",
            goals=context.get("goals"), standard_goals=context.get("standardGoals"))
        customer_id = _account_id(client)
        url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
               f"/customers/{customer_id}/googleAds:mutate")
        response = requests.post(
            url, headers=auth.google_ads_headers(client),
            data=json.dumps({"mutateOperations": operations,
                             "validateOnly": True, "partialFailure": False}),
            timeout=60)
        if response.status_code >= 400:
            return {"ready": False,
                    "message": "Google refused this campaign: "
                               + _google_message(response.text)}

        checks = len(operations)
        if not config.WRITE_ENABLED:
            return {"ready": False, "message": (
                f"Google validated this exact campaign ({checks} operations, "
                "nothing created). Publishing is switched off service wide "
                "while the write path is in its review week." + inherit_note)}
        if not _truthy(client.get("write_enabled")):
            return {"ready": False, "message": (
                f"Google validated this exact campaign ({checks} operations, "
                "nothing created). This client is not opted into publishing; "
                "reporting access never grants write access.")}

        token = secrets.token_urlsafe(24)
        idempotency_key = secrets.token_urlsafe(16)
        now = time.time()
        _db().collection(APPROVALS).document(_token_id(token)).set({
            "slug": slug, "actor": actor, "customer_id": customer_id,
            "draft_id": plan["id"], "revision": plan["revision"],
            "context_revision": plan["contextRevision"],
            # The account facts this approval rests on, recomputed and
            # compared at publish time (round 6b): goals with primacy and the
            # currency. Drift is a refusal, never a surprise.
            "account_seed": self._account_seed(
                customer_id, context["currency"], context["goals"]),
            "plan_json": json.dumps(plan, separators=(",", ":")),
            "plan_digest": hashlib.sha256(_canonical(plan)).hexdigest(),
            "asset_digests": digests, "budget_micros": budget,
            "operation_count": checks, "status": "READY",
            "idempotency_key": idempotency_key,
            "created_at": now, "expires_at": now + APPROVAL_TTL_SECONDS,
        })
        return {"ready": True, "token": token, "idempotencyKey": idempotency_key,
                "message": (f"Google validated this exact campaign ({checks} "
                            "operations, nothing created yet). Publishing "
                            "creates it paused, for review in the account."
                            + inherit_note)}

    # ------------------------------------------------------------- publish
    def _reconcile_campaign(self, client: dict, name: str) -> list:
        """What exists in the account under this campaign name? Returns
        [{resourceName, status, channelType}], possibly empty. The caller
        judges the evidence; this only collects it. Round 549: the lookup
        is shared with the standard builder (create_readback)."""
        try:
            import create_readback as _readback
        except ImportError:  # pragma: no cover - package layout
            from portal import create_readback as _readback
        return _readback.find_campaign_by_name(
            lambda query: _gads_search(client, query), name)

    def _release_lock(self, lock, claim_key: str) -> None:
        """Delete the lock only if it is still OURS, atomically.

        Round 6c checked ownership; round 6d (Codex's reproduction) makes
        the check and the delete ONE decision. Reading ownership and then
        deleting is two operations, and another request can take the lock
        between them -- attempt A would then free attempt B's replacement.
        So the delete carries a precondition on the exact document version
        the ownership read saw: if the lock changed in ANY way after that
        read, the store refuses the delete server side and the new holder's
        lock survives. This same primitive is what makes the stale-lock
        takeover safe: the loser of a takeover race holds a stale version
        and cannot delete the winner's fresh lock, and the create-only
        lock.create already admits exactly one winner.

        A refused delete is deliberately not retried and not raised: a
        leaked lock self heals through the stale takeover after ten
        minutes, while a wrongly freed one hands two writers one draft.
        """
        snap = lock.get()
        if not snap.exists or (snap.to_dict() or {}).get("claim") != str(claim_key):
            return
        try:
            lock.delete(option=_db().write_option(last_update_time=snap.update_time))
        except Exception:  # noqa: BLE001 - the lock moved on; not ours to free
            pass

    def _settle_row(self, slug: str, held: dict, status: str, message: str, names=()) -> None:
        """Round 808 (circles audit Nov 14, rank 2): the write_log row that
        settles the writer's UNKNOWN row, as create_readback.close writes
        one. The run id is the writer's own: the lock's claim is the
        approval's idempotency key, which _execute passed through
        _studio_run_id. The row id is lost_answers.row_id, so a repeat
        settle lands on the same row. Never raises: the claim decides the
        settle, and a lost row is only logged."""
        key = str((held or {}).get("claim") or "")
        if not key:
            return
        run_id = _studio_run_id({"idempotency_key": key})
        action = ("create_search" if (held or {}).get("campaign_type") == "SEARCH"
                  else "create_pmax")
        try:
            self.write_log(run_id=run_id, client_slug=slug,
                           customer_id=str(held.get("customer_id") or ""),
                           action=action, status=status, message=message,
                           resource_names=list(names or ()),
                           payload={"basis": "read back"}, actor="read back",
                           row_id=_lost_answers().row_id(slug, run_id, status))
        except Exception as exc:  # noqa: BLE001 - the settle stands without its row
            import logging
            logging.getLogger(__name__).warning(
                "studio read back: settling row not written (%s)", type(exc).__name__)

    def _settle_lock(self, slug: str, lock, campaign_name: str):
        """Resolve any earlier attempt for this draft before a new one runs.

        Round 6b introduced this; round 6c hardened it on Codex's
        reproduction. Two rules now hold. A lock whose claim document does
        not exist YET is an attempt in flight between its two writes, not a
        corpse: it answers "starting" until it is old enough to be a crash,
        and a crash before the claim existed is a crash before anything was
        sent. And reconciliation only believes evidence that actually
        matches the recorded attempt: the same account it ran against, one
        campaign, paused, of the recorded type. Anything else stays blocked,
        because "a campaign by that name exists somewhere in some state" is
        not proof of anything. Returns a result to answer with, or None when
        this attempt may proceed.
        """
        snap = lock.get()
        if not snap.exists:
            return None
        held = snap.to_dict() or {}
        held_claim = str(held.get("claim") or "-")
        claim = _db().collection(PUBLISHES).document(held_claim)
        prior = claim.get().to_dict() or {}
        status = prior.get("status")
        if not prior:
            if time.time() - float(held.get("at") or 0) < STALE_IN_PROGRESS_S:
                return {"status": "IN_PROGRESS", "message": (
                    "A publish for this draft is starting in another "
                    "request. Check the activity log before trying again.")}
            self._release_lock(lock, held_claim)  # crashed before its claim
            return None                           # existed: nothing was sent
        if status == "IN_PROGRESS" and \
                time.time() - float(prior.get("started_at") or 0) < STALE_IN_PROGRESS_S:
            return {"status": "IN_PROGRESS", "message": (
                "A publish for this draft is already running. Check the "
                "activity log before trying again.")}
        if status in ("UNKNOWN", "IN_PROGRESS"):
            client = self._client_row(slug)
            if not client:
                raise StudioDenied(404, "This client is not on record.")
            if _account_id(client) != str(held.get("customer_id") or ""):
                raise StudioDenied(409, (
                    "An earlier publish for this draft has an unknown "
                    "outcome on a DIFFERENT account than the one now "
                    "connected. Reconnect that account, or resolve the "
                    "attempt in it, before publishing this draft again."))
            # Round 553: a failed or incomplete read changes nothing and says so
            # (round 551 made a malformed row raise; it reached the person as
            # a plain server error).
            try:
                found = self._reconcile_campaign(client, held.get("campaign_name")
                                                 or campaign_name)
            except StudioDenied:
                raise
            except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
                # Review N553-2: the cause is kept in the server log (its type
                # only), so a lasting failure is not read as a passing one.
                import logging
                logging.getLogger(__name__).warning(
                    "studio read back: account read failed (%s)", type(exc).__name__)
                raise StudioDenied(503, (
                    "The account could not be read to check the earlier "
                    "publish for this draft, so nothing changed. Try again "
                    "shortly.")) from exc
            if not found:
                claim.set({"status": "ERROR", "message": (
                    "Reconciled: the earlier attempt did not create the "
                    "campaign."), "finished_at": time.time()}, merge=True)
                self._settle_row(slug, held, "ABSENT", (   # Round 808
                    "Reconciled: the earlier attempt did not create the "
                    "campaign."))
                self._release_lock(lock, held_claim)
                return None
            match = (len(found) == 1 and found[0]["status"] == "PAUSED"
                     and found[0]["channelType"] == held.get("campaign_type"))
            if not match:
                raise StudioDenied(409, (
                    "A campaign with this draft's name exists in the "
                    "account but does not match the recorded attempt "
                    "(status or type differ). Resolve it in the account; "
                    "publishing for this draft stays blocked until then."))
            message = ("Reconciled: the earlier attempt did create the "
                       "campaign. It is paused in the account; nothing "
                       "was created twice.")
            names = [found[0]["resourceName"]]
            # Round 553 (round 551 review note 1): the same atomic claim the
            # builders' read backs take, so a Studio read back and a builder
            # read back cannot both settle on one campaign. (An ordinary
            # publish takes no claim; Google's unique names cover that.)
            try:
                mine = _create_readback().claim_campaign(
                    _db(), account=_account_id(client), resource_name=names[0],
                    slug=slug, approval_id=f"studio:{held_claim}")
            except Exception as exc:  # noqa: BLE001 - an unread claim proves nothing
                raise StudioDenied(503, (
                    "The campaign found could not be claimed for the earlier "
                    "publish, so nothing changed. Try again shortly.")) from exc
            if not mine:
                raise StudioDenied(409, (
                    "A campaign with this draft's name exists in the "
                    "account, but another attempt has already claimed it as "
                    "the campaign it created. Resolve it in the account; "
                    "publishing for this draft stays blocked until then."))
            claim.set({"status": "APPLIED", "message": message,
                       "resource_names": names,
                       "finished_at": time.time()}, merge=True)
            self._settle_row(slug, held, "APPLIED", message, names)   # Round 808
            self._release_lock(lock, held_claim)
            # Round 543: the reconciled campaign was created, so its launch
            # follow up opens like any publish's, and the earlier attempt's
            # approval records what was created for the Brain's backstop.
            self._reconciled_launch(slug, prior, names)
            return {"status": "APPLIED", "message": message,
                    "resourceNames": names}
        if status == "APPLIED" and held.get("campaign_name") == campaign_name:
            self._release_lock(lock, held_claim)
            return {"status": "APPLIED",
                    "message": prior.get("message", "Already created."),
                    "resourceNames": prior.get("resource_names") or []}
        self._release_lock(lock, held_claim)  # definitive outcome, stale lock
        return None

    def publish_approved(self, slug: str, actor: str, approval: dict) -> dict:
        ref = _db().collection(APPROVALS).document(_token_id(approval["token"]))
        snap = ref.get()
        held = snap.to_dict() if snap.exists else None
        if (not held or held.get("slug") != slug
                or held.get("actor") != actor
                or held.get("draft_id") != approval.get("draftId")
                or held.get("revision") != approval.get("revision")
                or held.get("idempotency_key") != approval.get("idempotencyKey")):
            raise StudioDenied(409, "That approval does not match this draft. "
                                    "Validate again and review before publishing.")
        if time.time() > float(held.get("expires_at") or 0):
            raise StudioDenied(409, "The validation has expired. Validate "
                                    "again and review before publishing.")

        plan = json.loads(held["plan_json"])
        campaign_name = plan["campaign"]["name"]
        lock = _db().collection(LOCKS).document(f"{slug}:{held['draft_id']}")
        settled = self._settle_lock(slug, lock, campaign_name)
        if settled is not None:
            return settled
        our_claim = str(approval["idempotencyKey"])
        try:
            lock.create({"slug": slug, "draft_id": held["draft_id"],
                         "claim": our_claim,
                         "campaign_name": campaign_name,
                         "campaign_type": plan["campaign"]["type"],
                         "customer_id": held.get("customer_id"),
                         "at": time.time()})
        except Exception as exc:  # noqa: BLE001
            if _already_exists(exc):
                return {"status": "IN_PROGRESS", "message": (
                    "Another publish for this draft started at the same "
                    "moment. Check the activity log before trying again.")}
            raise

        claim = _db().collection(PUBLISHES).document(our_claim)
        try:
            claim.create({"slug": slug, "actor": actor, "status": "IN_PROGRESS",
                          "token_id": _token_id(approval["token"]),
                          "started_at": time.time()})
        except Exception as exc:  # noqa: BLE001
            self._release_lock(lock, our_claim)
            if _already_exists(exc):
                prior = claim.get().to_dict() or {}
                if prior.get("status") == "IN_PROGRESS":
                    return {"status": "IN_PROGRESS", "message": (
                        "This publish is already running. Check the account "
                        "or the activity log before trying again.")}
                return {"status": prior.get("status", "UNKNOWN"),
                        "message": prior.get("message", "Already handled."),
                        "resourceNames": prior.get("resource_names") or []}
            raise

        try:
            result = self._execute(slug, actor, held)
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as exc:
            # Google may or may not have received the mutate. That is an
            # UNKNOWN, recorded as one; the lock stays, and the next publish
            # attempt reconciles against the account before anything new is
            # created. Calling this an error would invite a duplicate.
            message = ("The request to the platform did not answer "
                       f"({type(exc).__name__}). The outcome is unknown: "
                       "nothing further will publish for this draft until "
                       "the next attempt checks the account and reconciles.")
            claim.set({"status": "UNKNOWN", "message": message,
                       "finished_at": time.time()}, merge=True)
            ref.set({"status": "UNKNOWN", "message": message}, merge=True)
            raise StudioDenied(502, message) from exc
        except Exception as exc:  # noqa: BLE001 - the claim must record the outcome
            if getattr(exc, "outcome", "") == "unknown":
                # Round 767 (src06-2): the writer reports a lost answer
                # (manage.GoogleUnknown: a 5xx, a timeout, a 200 without
                # receipts). Same state as the branch above: UNKNOWN on the
                # claim and the approval, and the lock stays held so the
                # next attempt reconciles against the account first.
                message = ("The answer was lost, so the campaign may or may "
                           "not have been created. Nothing will be sent again "
                           "automatically. A person should check the account "
                           "before trying again. What happened: "
                           + str(getattr(exc, "why", "") or exc)[:300])[:800]
                claim.set({"status": "UNKNOWN", "message": message,
                           "finished_at": time.time()}, merge=True)
                ref.set({"status": "UNKNOWN", "message": message}, merge=True)
                raise StudioDenied(502, message) from exc
            message = _said_to_person(slug, exc)   # round 772: the person's sentence
            claim.set({"status": "ERROR", "message": message,
                       "finished_at": time.time()}, merge=True)
            ref.set({"status": "ERROR", "message": message}, merge=True)
            self._release_lock(lock, our_claim)
            raise
        claim.set({"status": result["status"], "message": result["message"],
                   "resource_names": result.get("resourceNames") or [],
                   "finished_at": time.time()}, merge=True)
        # Round 543 (audit rank 24): the approval keeps what was created and
        # when, so the Brain's pass can open the launch follow up if the
        # hook below is lost.
        done = {"status": result["status"]}
        if result["status"] == "APPLIED":
            done.update(resource_names=list(result.get("resourceNames") or [])[:50], applied_at=time.time(),
                        run_id=_studio_run_id(held))   # round 774 (portal31-5): the launch joins its run
        ref.set(done, merge=True)
        self._release_lock(lock, our_claim)
        if result["status"] == "APPLIED":
            self._open_launch(slug, actor, {**held, **done}, _token_id(approval["token"]))
        return result

    def _reconciled_launch(self, slug: str, prior: dict, names: list) -> None:
        """Round 543: an UNKNOWN attempt that reconciliation found created.
        Its approval (the claim's token_id) takes APPLIED with what was
        created, and the launch follow up opens. Never raises."""
        try:
            approval_id = str((prior or {}).get("token_id") or "")
            if not approval_id:
                return
            ref = _db().collection(APPROVALS).document(approval_id)
            snap = ref.get()
            held = snap.to_dict() if snap.exists else None
            if not held or held.get("slug") != slug:
                return
            done = {"status": "APPLIED", "resource_names": list(names or [])[:50], "applied_at": time.time(),
                    "run_id": _studio_run_id(held)}   # round 774 (portal31-5)
            ref.set(done, merge=True)
            self._open_launch(slug, str(held.get("actor") or prior.get("actor") or ""), {**held, **done}, approval_id)
        except Exception:  # noqa: BLE001 - the reply stands; nothing here may change it
            pass

    def _open_launch(self, slug: str, actor: str, record: dict, approval_id: str) -> None:
        """Round 543: the created campaign opens its launch follow up
        (loop_launch.on_launch), paused and awaiting activation. Never
        raises into the reply."""
        try:
            try:
                import loop_launch as _launch
            except ImportError:  # pragma: no cover - package layout
                from portal import loop_launch as _launch
            _launch.on_launch(_db(), slug, actor, record, approval_id=approval_id, source="studio",
                              client=self._client_row(slug) or {})
        except Exception:  # noqa: BLE001 - the campaign exists; the producer backstops
            pass

    def _execute(self, slug: str, actor: str, held: dict) -> dict:
        from src import config
        from src.write import gads_assets, search
        from src.write import pmax
        client = self._client_row(slug)
        if not client:
            raise StudioDenied(404, "This client is not on record.")
        if _account_id(client) != held.get("customer_id"):
            raise StudioDenied(409, "The connected account changed after "
                                    "validation. Validate again.")
        plan = json.loads(held["plan_json"])

        # Round 6b: the approval's account facts are rechecked from FRESH
        # reads before anything executes. The writers re-enforce switches and
        # ceilings, but they know nothing of goals or currency; a goal
        # demoted after validation would otherwise publish a campaign the
        # reviewer never approved.
        rows = _gads_search(client, (
            "SELECT customer.currency_code, customer.time_zone "
            "FROM customer LIMIT 1"))
        customer = (rows[0].get("customer") or {}) if rows else {}
        currency = customer.get("currencyCode") or ""
        try:
            from zoneinfo import ZoneInfo
            account_today = dt.datetime.now(
                ZoneInfo(customer.get("timeZone") or "UTC")).date().isoformat()
        except Exception:  # noqa: BLE001
            account_today = dt.date.today().isoformat()
        fresh_goals = self._goals(client)
        fresh_seed = self._account_seed(_account_id(client), currency, fresh_goals)
        if fresh_seed != held.get("account_seed"):
            raise StudioDenied(409, "The account's goals or currency changed "
                                    "after validation. Validate again and review.")

        run_id = _studio_run_id(held)

        media: dict[str, str] = {}
        if plan["campaign"]["type"] == "PERFORMANCE_MAX":
            images = []
            for asset in plan["group"].get("assets") or []:
                held_bytes = self.media_bytes(slug, asset["id"])
                if held_bytes is None:
                    raise StudioDenied(409, "A validated image left the "
                                            "library. Validate again.")
                meta, data = held_bytes
                digest = hashlib.sha256(data).hexdigest()
                if digest != (held.get("asset_digests") or {}).get(asset["id"]):
                    raise StudioDenied(409, "An image changed after "
                                            "validation. Validate again.")
                images.append({"data": data, "name": meta.get("name") or asset["id"],
                               "id": asset["id"], "digest": digest})
            ensured = gads_assets.ensure_image_assets(
                client, images, run_id=run_id, actor=actor, dry_run=False)
            for image in images:
                media[image["id"]] = ensured["assets"][image["digest"]]
                # Remember the Google resource on the library entry so the
                # next campaign shows it and the validator can pin it.
                try:
                    self._media_col(slug).document(image["id"]).set(
                        {"resource_name": media[image["id"]]}, merge=True)
                except Exception:  # noqa: BLE001 - cosmetic
                    pass

        campaign = plan["campaign"]
        group = plan.get("group") or {}
        budget_type = campaign.get("budgetType") or "DAILY"
        start = campaign["startDate"]
        if budget_type != "TOTAL" and start <= account_today:
            start = ""  # start now is Google's default; see _plan_operations
        common = {"name": campaign["name"],
                  "budget_micros": int(campaign["budgetMicros"]),
                  "final_url": campaign["finalUrl"],
                  "bidding": compile_bidding(campaign),
                  "start_date": start,
                  "end_date": campaign.get("endDate") or "",
                  "language_id": campaign["languageId"],
                  "run_id": run_id, "actor": actor, "dry_run": False}
        _locs = campaign.get("locations") or []
        if campaign["type"] == "SEARCH":
            conv = self._search_conversion_args(plan, fresh_goals,
                                                self._standard_goals(client))
            outcome = search.create(
                client, budget_type=budget_type, groups=_search_groups(plan),
                negative_keywords=campaign.get("negativeKeywords") or [],
                locations=_locs,
                excluded_locations=campaign.get("excludedLocations") or [],
                geo_target_type=campaign.get("geoTargetType") or "PRESENCE",
                proximities=campaign.get("proximities") or [], **conv, **common)
        else:
            common["location_id"] = _locs[0] if _locs else ""
            fields: dict[str, list] = {}
            for asset in group.get("assets") or []:
                fields.setdefault(asset["role"], []).append(media[asset["id"]])
            outcome = pmax.create(
                client, assets={"HEADLINE": group["headlines"],
                                "DESCRIPTION": group["descriptions"],
                                "LONG_HEADLINE": group["longHeadlines"],
                                "BUSINESS_NAME": [group["businessName"]],
                                **fields},
                url_expansion_opt_out=not campaign.get("urlExpansion"),
                search_themes=group.get("searchThemes") or [], **common)
        created = outcome.get("resource_names") or []
        return {"status": "APPLIED",
                "message": (f"Created paused: “{campaign['name']}”, "
                            f"{len(created)} resources. Review it in the "
                            "account, then enable it there. For the change "
                            "log: " + (outcome.get("change_log_line") or "")),
                "resourceNames": created}

    # ------------------------------------------------------------ snapshot
    def snapshot(self, slug: str, actor: str, context: dict | None = None) -> dict:
        """The audit tab's observations, from real reads, honest about gaps.

        Every value is None until a read supplies it, and a failed read
        leaves None rather than a guess: the browser renders None as "data
        needed", which is the truth.
        """
        client = self._client_row(slug) or {}
        values: dict = {"autoTagging": None, "currencyMatches": None,
                        "goalPrimary": None, "goalHasData": None,
                        "biddingFitsGoal": None, "budgetLimited": None,
                        "disapprovedAds": None, "requiredAssetsPresent": None,
                        "negativeConflicts": None, "qualityScoreAvailable": None,
                        "locationModeMatches": None, "networkMatches": None,
                        "datedPlanPresent": None, "pacingWithinTolerance": None}
        partial = False
        try:
            rows = _gads_search(client, (
                "SELECT customer.auto_tagging_enabled FROM customer LIMIT 1"))
            if rows:
                values["autoTagging"] = bool(
                    (rows[0].get("customer") or {}).get("autoTaggingEnabled"))
        except Exception:  # noqa: BLE001
            partial = True
        try:
            rows = _gads_search(client, (
                "SELECT campaign.id, campaign.primary_status_reasons "
                "FROM campaign WHERE campaign.status = 'ENABLED' LIMIT 500"))
            reasons = [reason for row in rows for reason in
                       ((row.get("campaign") or {}).get("primaryStatusReasons") or [])]
            values["budgetLimited"] = "BUDGET_CONSTRAINED" in reasons
        except Exception:  # noqa: BLE001
            partial = True
        try:
            rows = _gads_search(client, (
                "SELECT ad_group_ad.ad.id FROM ad_group_ad "
                "WHERE ad_group_ad.status != 'REMOVED' AND "
                "ad_group_ad.policy_summary.approval_status = 'DISAPPROVED' "
                "LIMIT 100"))
            values["disapprovedAds"] = len(rows)
        except Exception:  # noqa: BLE001
            partial = True
        try:
            rows = _gads_search(client, (
                "SELECT ad_group_criterion.quality_info.quality_score "
                "FROM keyword_view WHERE campaign.status = 'ENABLED' LIMIT 50"))
            if rows:
                values["qualityScoreAvailable"] = any(
                    ((r.get("adGroupCriterion") or {}).get("qualityInfo") or {})
                    .get("qualityScore") for r in rows)
        except Exception:  # noqa: BLE001
            partial = True
        if context:
            registry_currency = str(client.get("currency") or "").strip().upper()
            if registry_currency:
                values["currencyMatches"] = registry_currency == context["currency"]
        try:
            doc = self._client_doc(slug)
            if isinstance(doc, dict):
                plan = _budgets.read_plan(doc, "gads")
                values["datedPlanPresent"] = plan.get("kind") == "local_plan"
        except Exception:  # noqa: BLE001
            partial = True
        try:
            state = self.load_draft(slug, actor)
            goal_id = ((state or {}).get("draft") or {}).get("goalId")
            if goal_id and context:
                goal = next((g for g in context["goals"] if g["id"] == goal_id), None)
                if goal is not None:
                    values["goalPrimary"] = bool(goal.get("primary"))
        except Exception:  # noqa: BLE001
            partial = True
        account = _account_id(client)
        return {
            "source": "Live Google Ads reads at open"
                      + (" (some reads were unavailable)" if partial else ""),
            "observedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "scope": f"Account {account[:3]}-{account[3:6]}-{account[6:]}"
                     if len(account) == 10 else "Account",
            "notApplicable": [],
            "values": values,
        }


def _google_message(body: str) -> str:
    """Google's actual words, out of the envelope, bounded. The round 5
    doctrine: an inner error code is never lost to a truncation cap.
    Round 148 (T148O): the extraction lives in src/write/manage.py
    (google_sentence), so the Manage writer carries the same words when
    Google refuses a real send; this is that function, unchanged."""
    from src.write.manage import google_sentence
    return google_sentence(body)


# ---------------------------------------------------------------- the page
def ads_audit_href(slug: str) -> str:
    """Round 141: the one account audit (ads_routes: /c/<slug>/ads/gads/audit)."""
    return f"/c/{urllib.parse.quote(str(slug), safe='')}/ads/gads/audit"


SECTIONS = (
    ("builder", "Campaign builder",
     "Draft a Search or Performance Max campaign step by step, in one "
     "popup. Everything is validated by Google before anything can be "
     "approved."),
    ("library", "Creative library",
     "Upload and crop the images a campaign will use. Originals stay in "
     "September's library; account assets are created only at publish."),
    # Round 141: the fourteen check audit and its review queue are retired;
    # the Audit page's 56 checks cover all fourteen, with the two scores and
    # follow ups. The card opens that page.
    ("ads-audit", "Account audit",
     "56 checks with a check score and a money score, run by the Brain every "
     "day. Opens the Audit page."),
)


def _mount_html(slug: str, client_ctx: dict, csrf: str, snapshot: dict,
                open_mode: str) -> str:
    """The studio mount and its boot script, shared by the Create campaign
    and Creative library pages. The client context is the server's, never
    the browser's; the blueprint recomputes it on every validate."""
    # Round 33: accountToday and timezone ride the mount.
    #
    # context() has computed both since the studio shipped, and this
    # allowlist silently dropped them, so a fresh draft seeded its start
    # date from the BROWSER clock (google-studio.js). Server side
    # validation compares the start against the account's own today, so
    # anyone west of the account timezone was offered a date the server
    # then rejected as being in the past. The account's day is the only
    # day Google will accept; it is the only one the form may propose.
    mount_client = {key: client_ctx[key] for key in (
        "slug", "customerId", "currency", "accountCurrency", "contextRevision",
        "goals", "locations", "languages", "label",
        "accountLabel", "accountToday", "timezone")}
    # Round 46: the account's saved text assets ride the mount so a copy row
    # can reuse an approved line. It is a read only convenience; the plan
    # still carries the text the operator kept, and validate reads the
    # account afresh, so nothing here is authorization.
    mount_client["textAssets"] = client_ctx.get("textAssets") or {"state": "unavailable", "items": []}
    payload = json.dumps({"client": mount_client, "snapshot": snapshot,
                          "csrf": csrf, "open": open_mode},
                         separators=(",", ":"))
    payload = payload.replace("</", "<\\/")
    return (
        f"<div id='studio-root'></div>"
        f"<script id='studio-data' type='application/json'>{payload}</script>"
        """<script>
(function () {
  var el = document.getElementById('studio-data');
  if (!el) return;
  // 2026-09-14 (Jefe, open since round 62): the builder did not open on a
  // Turbo navigation and only a hard reload fixed it. The guard was this
  // element's own data-booted attribute. Turbo caches the DOM with its
  // attributes, so a restored page arrives already marked as booted while
  // the script that marked it is long gone, and the guard then turned every
  // return visit into a silent nothing. I blamed mid-ship revision skew for
  // this twice. It was never that.
  //
  // The guard has to sit on the element object, which a restored snapshot
  // never shares, rather than on an attribute the snapshot copies. The stale
  // attribute is cleared on the way past so pages cached before this ship
  // recover on their next visit instead of staying broken.
  el.removeAttribute('data-booted');
  var booted = window.__septemberStudioBooted
    || (window.__septemberStudioBooted = new WeakSet());
  if (booted.has(el)) return;
  booted.add(el);
  var data = JSON.parse(el.textContent);
  var waited = 0;
  function boot() {
    // Round 141: the builder reads the location picker the moment it mounts
    // (a fresh draft starts on the United States), and geo-picker.js is its
    // own deferred script that can arrive after google-studio.js. Mounting
    // between the two threw "Cannot read properties of undefined (reading
    // 'US')" and left the panel blank, on about one load in six in the
    // browser pass. Both are waited for.
    if (!window.SeptemberStudio || !window.SeptemberGeoPicker) {
      waited += 25;
      // A blank panel and a panel that is still loading look identical, and
      // waiting forever for a script that is never arriving is the worse of
      // the two. Say so, and give a way out.
      if (waited > 8000) {
        var box = document.getElementById('studio-root');
        if (box && !box.children.length) {
          box.innerHTML = '<div class="gs-boot-failed" role="alert">'
            + '<strong>The campaign builder did not start.</strong>'
            + '<p>Its script did not load on this page. Nothing was sent to '
            + 'Google Ads, and any saved draft is untouched.</p>'
            + '<p><a href="' + location.pathname + location.search + '">'
            + 'Reload this page</a></p></div>';
        }
        return;
      }
      return setTimeout(boot, 25);
    }
    var adapter = SeptemberStudio.httpAdapter({
      baseUrl: '/c/' + data.client.slug + '/studio', csrf: data.csrf });
    var studio = null;
    var mounting = SeptemberStudio.mount(document.getElementById('studio-root'),
      {client: data.client, adapter: adapter, snapshot: data.snapshot})
      .then(function (s) { studio = s; return s; });
    document.querySelectorAll('[data-studio-open]').forEach(function (a) {
      a.addEventListener('click', function (e) {
        e.preventDefault();
        mounting.then(function () { studio.open(a.dataset.studioOpen); });
      });
    });
    if (data.open && data.open !== 'none') {
      mounting.then(function () { studio.open(data.open); });
    }
    document.addEventListener('turbo:before-cache', function () {
      if (studio) { try { studio.destroy(); } catch (e) {} studio = null; }
    }, { once: true });
  }
  boot();
})();
</script>""")


def render_body(slug: str, client_ctx: dict, csrf: str, snapshot: dict,
                writes_enabled: bool, open_mode: str = "builder",
                agency: bool = True) -> str:
    """The Create campaign page BODY, rendered inside the portal's own
    workspace shell (round 6e, from Jefe's review of the shipped page: the
    standalone dark page looked like a different product because it was
    one). The shell brings the rail, the breadcrumb under Google Ads, and
    base.css; this body brings the section cards and the mount, and the
    campaign builder opens on arrival instead of an empty page.

    The client context here is the server's, never the browser's: the mount
    receives exactly what context() computed, and the blueprint recomputes
    it on every validate, so nothing the page could edit is authorization.
    """
    from html import escape as esc
    if open_mode not in ("builder", "pmax", "library", "audit", "queue",
                         "manage", "campaigns", "adgroups", "keywords",
                         "searchterms", "assets", "audience", "neglists",
                         "none"):
        open_mode = "builder"
    primaries = [g["label"] for g in client_ctx.get("goals", [])
                 if g.get("primary")]
    facts = " &middot; ".join(x for x in (
        esc(client_ctx.get("accountLabel", "")),
        esc(client_ctx.get("currency", "")),
        (f"optimizes toward {esc(', '.join(primaries[:3]))}"
         + (f" and {len(primaries) - 3} more" if len(primaries) > 3 else "")
         if primaries else ""),
    ) if x)
    notice = ("" if writes_enabled else
              "<p class='muted'>Publishing is in its review period: drafts "
              "save, images upload and Google validates every plan, and "
              "nothing is created in the account yet.</p>")
    cards = "".join(
        f"<div class='card studio-card'><h2>{esc(title)}</h2>"
        f"<p class='muted'>{esc(text)}</p>"
        + (f"<a class='btn ghost' href='{esc(ads_audit_href(slug), quote=True)}'>Open</a></div>"
           if mode == "ads-audit" else
           f"<a class='btn ghost' href='/c/{esc(slug, quote=True)}/studio?open={mode}' "
           f"data-studio-open='{mode}'>Open</a></div>")
        for mode, title, text in SECTIONS
        # Round 141: the Audit page is the agency's; nobody else gets a door
        # to a page that would refuse them.
        if agency or mode != "ads-audit")
    return (
        f"<div class='card'><h2>Create campaign</h2>"
        f"<p class='muted'>{facts}</p>{notice}</div>"
        f"<div class='studio-grid'>{cards}</div>"
        + _mount_html(slug, client_ctx, csrf, snapshot, open_mode))


def render_manage_body(slug: str, client_ctx: dict, csrf: str,
                       snapshot: dict, open_mode: str = "manage", initial_view=None,
                       agency: bool = True) -> str:
    """The Manage campaign page BODY. Round 51 (Jefe): the whole thing is an
    inline page, not a modal. The picker cards render on the page itself, and
    picking a card swaps the picker for that view on the same page. No dialog,
    no popup for the column picker either -- it is a panel above the table."""
    from html import escape as esc
    slug_q = esc(slug, quote=True)
    facts = " &middot; ".join(x for x in (
        esc(client_ctx.get("accountLabel", "")),
        esc(client_ctx.get("currency", "")),
    ) if x)
    account_id = re.sub(r"\D", "", str(client_ctx.get("customerId", "")))
    fmt_account = "-".join((account_id[:3], account_id[3:6], account_id[6:])) \
        if len(account_id) == 10 else account_id
    payload = json.dumps({
        "slug": slug, "customerId": client_ctx.get("customerId", ""),
        "accountId": fmt_account,
        "accountLabel": client_ctx.get("accountLabel", ""),
        "currency": client_ctx.get("currency", ""),
        "accountToday": client_ctx.get("accountToday", ""),
        "csrf": csrf, "openMode": open_mode, "snapshot": snapshot,
        "queue": client_ctx.get('queue', []),
        "agency": bool(agency),
    }, separators=(",", ":")).replace("</", "<\\/")
    # Round 52 (Jefe): the picker is server rendered here inside the page,
    # so it appears immediately with no dependence on JS. manage.js enhances
    # it (adds click handlers, drills, columns, saved sets), but the door
    # cards are present in the initial HTML and are already links to the
    # matching view URLs. Nothing here opens a modal, nothing here loads the
    # studio dialog.
    doors = (
        ("ads-audit", "Account audit",
         "56 checks with a check score and a money score. Opens the Audit page."),
        ("campaigns", "Campaign view",
         "Every campaign in the account. Click a campaign to open its ad groups."),
        ("adgroups", "Ad group view",
         "Ad groups, account wide or scoped to the campaign you clicked. Click an ad group to open its keywords."),
        ("keywords", "Keywords",
         "Keywords, account wide or scoped by the drill down. Tick a keyword to open its search terms."),
        ("searchterms", "Search Terms",
         "What people actually typed. Account level or scoped to a campaign, an ad group, or one keyword."),
        ("assets", "Assets",
         "Live assets at the field type grain Google uses. Filter by type inside."),
        ("audience", "Audience",
         "Audiences attached to ad groups, with their performance."),
        ("neglists", "Negative keyword lists",
         "The account's shared negative keyword lists, how many keywords each holds and how many campaigns use it."),
    )
    def _door(mode: str, label: str, desc: str) -> str:
        if mode == "ads-audit":
            return (f"<a class='mc-tile' href='{esc(ads_audit_href(slug), quote=True)}'>"
                    f"<strong>{esc(label)}</strong>"
                    f"<span class='muted'>{esc(desc)}</span></a>")
        href = f"/c/{slug_q}/manage?open={mode}"
        return (f"<a class='mc-tile' data-mc-view='{esc(mode, quote=True)}' "
                f"href='{href}'>"
                f"<strong>{esc(label)}</strong>"
                f"<span class='muted'>{esc(desc)}</span></a>")
    picker_html = ("<div class='card mc-picker'>"
                   "<h3>Pick what to look at</h3>"
                   "<p class='muted'>Explore your account and review changes on this page.</p>"
                   "<nav class='mc-grid' aria-label='Manage campaign views'>"
                   + "".join(_door(m, l, d) for m, l, d in doors if agency or m != "ads-audit")
                   + "</nav></div>")
    if initial_view is not None:
        if initial_view.get('state') == 'complete':
            columns = initial_view.get('columns', [])
            head = ''.join(f"<th>{esc(str(c['label']))}</th>" for c in columns)
            rows = ''.join('<tr>' + ''.join(f"<td>{esc(str(r.get(c['key']) if r.get(c['key']) is not None else '—'))}</td>" for c in columns) + '</tr>' for r in initial_view.get('rows', []))
            rows = rows or f"<tr><td colspan='{max(1,len(columns))}'>No rows returned for this date range.</td></tr>"
            picker_html += f"<section class='card'><h3>{esc(open_mode)}</h3><div class='mc-tablewrap'><table class='mc-table'><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div></section>"
        else:
            picker_html += f"<p role='alert'>{esc(str(initial_view.get('error') or 'Account view unavailable.'))}</p>"
    return (
        f"<div class='card mc-heading'>"
        f"<div class='mc-headtxt'><h2>Manage campaign</h2>"
        f"<p class='muted'>Google Ads {esc(fmt_account)} &middot; "
        f"{facts}</p></div></div>"
        f"<div id='manage-root' data-manage-root>{picker_html}</div>"
        f"<script id='manage-data' type='application/json'>{payload}</script>"
        "<noscript>Choose a view above to read its account table. Interactive controls require JavaScript.</noscript>")


def render_library_body(slug: str, client_ctx: dict, csrf: str,
                        snapshot: dict, writes_enabled: bool,
                        media_rows: list, meta_ready: bool,
                        video_rows: list | None = None,
                        youtube: dict | None = None,
                        connect_url: str = "",
                        html_rows: list | None = None,
                        channels: dict | None = None) -> str:
    """The Creative library page BODY (round 7, Jefe: the library is its
    own sub tab under Google Ads, and creative uploaded here can be sent
    onward to the channels the client's permissions actually cover).

    media_rows come from the host's own store: name, dimensions, and per
    channel state (a Google asset resource name set at publish or push, a
    Meta image hash set by a push). The channel truth is stated, never
    assumed: Meta appears only when the account is connected, permission
    is proven by Meta on the first upload, video is named as not here yet,
    and Google video is named as a YouTube matter because that is Google's
    rule, not September's.
    """
    from html import escape as esc
    channel_note = (
        "<p class='muted'>Where creative can go from here: "
        "<b>Google Ads</b> as account image assets (created at publish, or "
        "pushed from this list); "
        + ("<b>Meta</b> as ad account images through the connected "
           "credentials. Meta itself confirms permission on the first "
           "upload, and an image in the account library serves nothing "
           "until a person builds an ad with it"
           if meta_ready else
           "<b>Meta</b> is not available for this client yet (no connected "
           "ad account with write opt in)")
        + ". Video has its own section below: YouTube is the carrier for "
        "Google Ads, and Meta takes the file directly.</p>")
    notice = ("" if writes_enabled else
              "<p class='muted'>The publishing review period is on: channel "
              "pushes are switched off by the same master switch as "
              "campaign publishing, and every attempt is recorded as "
              "refused rather than pretending.</p>")
    rows = "".join(
        f"<tr><td>{esc(m['name'])}</td>"
        f"<td>{m['width']} &times; {m['height']}</td>"
        f"<td>{'in account' if m.get('google') else '&mdash;'}</td>"
        f"<td>{('hash ' + esc(str(m['meta'])[:12])) if m.get('meta') else '&mdash;'}</td>"
        f"<td>" + (f"<button class='btn ghost' data-push='{esc(m['id'])}'>"
                   f"Send to Meta</button>" if meta_ready and not m.get('meta')
                   else "")
        # Round 103: Google Ads offers a crop where a ratio does not fit, and
        # this library did not, so a 9:16 static simply could not enter a
        # Performance Max asset group. Every role Google accepts is offered;
        # the crop refuses rather than upscaling when the source is too small.
        + (f"<button class='btn ghost' data-gads='{esc(m['id'])}'>"
           f"Send to Google Ads</button>" if not m.get('google') else "")
        + f" <select data-crop='{esc(m['id'])}' aria-label='Crop "
          f"{esc(m['name'], True)} to a ratio'>"
          f"<option value=''>Crop to&hellip;</option>"
          f"<option value='MARKETING_IMAGE'>Landscape 1.91:1</option>"
          f"<option value='SQUARE_MARKETING_IMAGE'>Square 1:1</option>"
          f"<option value='PORTRAIT_MARKETING_IMAGE'>Portrait 4:5</option>"
          f"<option value='LANDSCAPE_LOGO'>Landscape logo 4:1</option>"
          f"</select>"
        + "</td></tr>"
        for m in media_rows) or \
        "<tr><td colspan='5' class='muted'>Nothing uploaded yet. The " \
        "library below takes JPEG or PNG up to 5,120 KB.</td></tr>"
    wizard_payload = json.dumps({
        "slug": slug, "csrf": csrf,
        "channels": channels or {}}, separators=(",", ":")).replace("</", "<\\/")
    html_list = "".join(
        f"<li>{esc(h['name'])} &middot; {h['bytes'] / 1024:,.0f} KB "
        f"<span class='muted'>library only for now: the platforms gate "
        f"HTML5 creative behind their own programs</span></li>"
        for h in (html_rows or []))
    html_card = (f"<div class='card'><h2>HTML</h2><ul class='ready'>"
                 f"{html_list}</ul></div>") if html_list else ""
    # Round 12 (the Loom): the library is a VISUAL grid first -- one card
    # per asset with a display tile built from the file's own name (a
    # conceptual tile, honestly labeled; original image retrieval is a
    # named follow-on), the kind and size, and the per-channel truth as
    # chips. The dense tables survive underneath in a disclosure, because
    # library housekeeping is real work too.
    def _tile_text(name: str) -> str:
        stem = str(name or "creative").rsplit(".", 1)[0]
        words = [w for w in re.split(r"[-_\s]+", stem) if w][:4] or ["creative"]
        mid = (len(words) + 1) // 2
        return (esc(" ".join(words[:mid]).upper())
                + ("<br>" + esc(" ".join(words[mid:]).upper()) if words[mid:] else ""))

    cards = ""
    for m_row in media_rows:
        g_chip = ("<span class='chipst ok'>Google Ads &middot; asset ready</span>"
                  if m_row.get("google") else
                  "<span class='chipst'>Google Ads &middot; not sent</span>")
        m_chip = (f"<span class='chipst ok'>Meta &middot; hash {esc(str(m_row['meta'])[:12])}</span>"
                  if m_row.get("meta") else
                  ("<span class='chipst'>Meta &middot; not sent</span>" if meta_ready
                   else "<span class='chipst'>Meta &middot; not connected</span>"))
        # Round 22 (named follow-on from round 12): the REAL image rides
        # the card, served by the existing authorized preview route; the
        # name tile stays underneath as the honest fallback when the
        # bytes cannot load, so a broken read never shows a broken icon.
        cards += (f"<article class='asset' data-kind='image'>"
                  f"<div class='asset-art has-img'>"
                  f"<strong>{_tile_text(m_row['name'])}</strong>"
                  f"<img src='/c/{esc(slug, quote=True)}/studio/media/"
                  f"{esc(str(m_row['id']), quote=True)}/file' alt='' "
                  f"loading='lazy' onerror='this.remove()'></div>"
                  f"<div class='asset-info'><h3>{esc(m_row['name'])}</h3>"
                  f"<p>Image &middot; {m_row['width']} &times; {m_row['height']}</p>"
                  f"<div class='asset-channels'>{g_chip}{m_chip}</div></div></article>")
    for v_row in (video_rows or []):
        yt_chip = ("<span class='chipst ok'>YouTube &middot; unlisted upload</span>"
                   if v_row.get("youtube") else
                   "<span class='chipst warn'>YouTube &middot; required for Google</span>")
        vg_chip = ("<span class='chipst ok'>Google Ads &middot; video asset</span>"
                   if v_row.get("gads") else
                   "<span class='chipst'>Google Ads &middot; not sent</span>")
        vm_chip = ("<span class='chipst ok'>Meta &middot; in account</span>"
                   if v_row.get("meta") else
                   "<span class='chipst'>Meta &middot; not sent</span>")
        cards += (f"<article class='asset' data-kind='video'>"
                  f"<div class='asset-art lilac'><strong>{_tile_text(v_row['name'])}"
                  f" &#9655;</strong></div>"
                  f"<div class='asset-info'><h3>{esc(v_row['name'])}</h3>"
                  f"<p>Video &middot; {v_row['bytes'] / 1048576:,.1f} MB</p>"
                  f"<div class='asset-channels'>{yt_chip}{vg_chip}{vm_chip}</div>"
                  f"</div></article>")
    for h_row in (html_rows or []):
        cards += (f"<article class='asset' data-kind='html'>"
                  f"<div class='asset-art peach'><strong>{_tile_text(h_row['name'])}"
                  f"</strong></div>"
                  f"<div class='asset-info'><h3>{esc(h_row['name'])}</h3>"
                  f"<p>HTML &middot; library only for now: the platforms gate "
                  f"HTML5 creative behind their own programs</p>"
                  f"<div class='asset-channels'><span class='chipst'>No delivery "
                  f"channel</span></div></div></article>")
    n_assets = len(media_rows) + len(video_rows or []) + len(html_rows or [])
    grid = (f"<div class='asset-grid'>{cards}</div>" if cards else
            "<p class='empty'>Nothing uploaded yet. Add creative takes "
            "images (JPEG, PNG), video (MP4, MOV) and HTML in one batch.</p>")

    return (
        f"<div class='gx'>"
        f"<div class='page-head'><div class='page-title'>"
        f"<span class='g' aria-hidden='true'>&#9672;</span><div>"
        f"<h1>Creative</h1>"
        f"<p>{esc(str(client_ctx.get('label') or slug))} &middot; the "
        f"library is separate from ad delivery</p></div></div>"
        f"<div class='actions'>"
        f"<button type='button' class='btn' data-upload-wizard>"
        f"<span aria-hidden='true'>+</span> Add creative</button></div></div>"
        f"<div class='creative-tabs'>"
        f"<span class='on'>Creative library</span>"
        f"<a href='/c/{esc(slug, quote=True)}/creative-briefs'>Creative "
        f"briefs</a></div>"
        f"<script id='creative-channels' type='application/json'>"
        f"{wizard_payload}</script>"
        f"<div class='toolbar'><p class='small'>{n_assets} asset"
        f"{'s' if n_assets != 1 else ''} &middot; your library is separate "
        f"from ad delivery</p>"
        f"<select data-gx-kind aria-label='Filter creative type'>"
        f"<option value='all'>All file types</option>"
        f"<option value='image'>Images</option>"
        f"<option value='video'>Video</option>"
        f"<option value='html'>HTML</option></select></div>"
        f"{grid}"
        f"<p class='scope'>Images route directly to eligible account asset "
        f"libraries. Google Ads video uses YouTube first; unlisted videos "
        f"can be viewed by anyone with the link. HTML remains library "
        f"only.</p>"
        # The channel sign in lives in this card. It was inside the
        # collapsed disclosure below, so a reader who had never expanded
        # "table view" could not see that YouTube was unconnected, and
        # the one control that fixes it was invisible. Channel state is
        # page level state; it is not housekeeping.
        + _video_section(slug, video_rows or [], youtube, connect_url,
                         writes_enabled)
        + f"<details class='gx-tables'><summary>Table view and per "
        f"asset pushes</summary>"
        f"<div class='card'><h2>Creative library</h2>{channel_note}{notice}"
        f"<div style='overflow-x:auto'><table>"
        f"<tr><th>Creative</th><th>Size</th><th>Google Ads</th><th>Meta</th>"
        f"<th></th></tr>{rows}</table></div>"
        f"<p class='muted' data-push-status role='status'></p></div>"
        + html_card
        + "</details></div>"
        + _mount_html(slug, client_ctx, csrf, snapshot, "library")
        + """<script>
(function () {
  var status = document.querySelector('[data-push-status]');
  var payload = JSON.parse(document.getElementById('studio-data').textContent);
  function post(url, options) {
    options = options || {};
    options.method = 'POST'; options.credentials = 'same-origin';
    options.headers = Object.assign({'X-CSRF-Token': payload.csrf},
                                    options.headers || {});
    return fetch(url, options).then(function (r) {
      return r.json().then(function (j) { return {ok: r.ok, body: j}; });
    });
  }
  document.querySelectorAll('[data-gads]').forEach(function (b) {
    b.addEventListener('click', function () {
      b.disabled = true;
      status.textContent = 'Creating the image asset in Google Ads...';
      post('/c/' + payload.slug + '/creative/push/' + b.dataset.gads + '/gads')
        .then(function (out) {
          status.textContent = out.body.message || (out.ok ? 'Sent.' : 'Refused.');
          if (out.ok) { location.reload(); } else { b.disabled = false; }
        })
        .catch(function () { status.textContent = 'That did not answer.'; b.disabled = false; });
    });
  });
  document.querySelectorAll('[data-crop]').forEach(function (sel) {
    sel.addEventListener('change', function () {
      var target = sel.value; if (!target) { return; }
      sel.disabled = true;
      status.textContent = 'Cropping to ' + sel.options[sel.selectedIndex].text + '...';
      post('/c/' + payload.slug + '/creative/' + sel.dataset.crop + '/crop/' + target)
        .then(function (out) {
          status.textContent = out.body.message ||
            (out.ok ? ('Saved ' + (out.body.name || 'the crop') +
                       '. The original is untouched.') : 'Refused.');
          if (out.ok) { setTimeout(function () { location.reload(); }, 900); }
          else { sel.disabled = false; sel.value = ''; }
        })
        .catch(function () { status.textContent = 'The crop did not answer.'; sel.disabled = false; });
    });
  });
  document.querySelectorAll('[data-push]').forEach(function (b) {
    b.addEventListener('click', function () {
      b.disabled = true;
      status.textContent = 'Sending to Meta...';
      post('/c/' + payload.client.slug + '/creative/push/' +
           encodeURIComponent(b.dataset.push))
        .then(function (out) {
          status.textContent = out.body.message ||
            (out.ok ? 'Done.' : 'The push was refused.');
          if (out.ok && out.body.hash) {
            b.closest('tr').children[3].textContent =
              'hash ' + String(out.body.hash).slice(0, 12);
            b.remove();
          } else { b.disabled = false; }
        })
        .catch(function () {
          status.textContent = 'The push did not answer; nothing to show.';
          b.disabled = false;
        });
    });
  });
  var vstatus = document.querySelector('[data-video-status]');
  var vform = document.querySelector('[data-video-form]');
  if (vform) {
    var dform = document.querySelector('[data-drive-import]');
    if (dform) dform.addEventListener('submit', function (e) {
      e.preventDefault();
      var link = dform.querySelector('input').value.trim();
      if (!link) { return; }
      dform.querySelector('button').disabled = true;
      vstatus.textContent = 'Importing from Drive... large folders can ' +
        'take a few minutes.';
      post('/c/' + payload.client.slug + '/creative/import/drive',
           {body: JSON.stringify({link: link}),
            headers: {'Content-Type': 'application/json'}})
        .then(function (out) {
          vstatus.textContent = out.body.message || (out.ok ? 'Imported.' : 'Refused.');
          if (out.ok && (out.body.imported || []).length) { setTimeout(function(){location.reload();}, 1200); }
          else { dform.querySelector('button').disabled = false; }
        })
        .catch(function () {
          vstatus.textContent = 'The import did not answer.';
          dform.querySelector('button').disabled = false;
        });
    });
    vform.addEventListener('submit', function (e) {
      e.preventDefault();
      var input = vform.querySelector('input[type=file]');
      if (!input.files.length) { return; }
      var body = new FormData();
      body.append('file', input.files[0]);
      vform.querySelector('button').disabled = true;
      vstatus.textContent = 'Uploading ' + input.files[0].name +
        ' to the library...';
      post('/c/' + payload.client.slug + '/creative/video', {body: body})
        .then(function (out) {
          vstatus.textContent = out.body.message ||
            (out.ok ? 'Saved. Reload to see it listed.' : 'Refused.');
          if (out.ok) { location.reload(); }
          else { vform.querySelector('button').disabled = false; }
        })
        .catch(function () {
          vstatus.textContent = 'The upload did not answer.';
          vform.querySelector('button').disabled = false;
        });
    });
  }
  document.querySelectorAll('[data-vpush]').forEach(function (b) {
    b.addEventListener('click', function () {
      b.disabled = true;
      vstatus.textContent = 'Sending to ' + b.dataset.channel + '...';
      post('/c/' + payload.client.slug + '/creative/video/' +
           encodeURIComponent(b.dataset.vpush) + '/push/' + b.dataset.channel)
        .then(function (out) {
          vstatus.textContent = out.body.message ||
            (out.ok ? 'Done.' : 'The push was refused.');
          if (out.ok) { location.reload(); } else { b.disabled = false; }
        })
        .catch(function () {
          vstatus.textContent = 'The push did not answer; nothing to show.';
          b.disabled = false;
        });
    });
  });
})();
</script>""")


def _video_section(slug: str, video_rows: list, youtube: dict | None,
                   connect_url: str, writes_enabled: bool) -> str:
    """The video half of the library (round 8). YouTube is Google's
    carrier: Google Ads has no direct video file ingestion, so the path is
    channel first, asset second, and the page says so instead of hiding it."""
    from html import escape as esc
    info = youtube or {}
    channel = (info.get("channel_title") or "").strip()
    # Round 100d: the CHANNEL ID is the evidence that an upload has
    # somewhere to land. The display name is not evidence. Deriving the
    # connected state from the name meant a real connection whose title
    # lookup failed rendered as "not connected", and every send button
    # stayed hidden behind a cosmetic field.
    connected = bool((info.get("channel_id") or "").strip())
    reason = (info.get("reason") or "").strip()
    # A sign in recorded by the pre-100d callback, which called a token
    # without a channel "connected". Say what is actually wrong with it.
    half = (not connected) and info.get("status") == "connected"
    unlisted = ("Videos upload UNLISTED: not listed, searchable or on the "
                "channel page, but anyone with the link can watch.")
    # Round 101: two scopes. The agency channel is the default for every
    # client; a client's own channel overrides it for that client alone. The
    # page names WHICH one is in play, because "connected" alone would let an
    # operator believe a client's video is going somewhere it is not.
    scope = (info.get("scope") or "").strip()
    if connected and channel and scope == "agency":
        yt_note = (f"<p class='muted'>Uploads go to the agency channel "
                   f"<b>{esc(channel)}</b>, which serves every client that "
                   f"has not connected its own. {unlisted}</p>")
        if connect_url:
            yt_note += (f"<p class='ytconnect'><a class='btn ghost' "
                        f"data-turbo='false' target='_blank' rel='noopener' "
                        f"href='{esc(connect_url, quote=True)}'>Use this "
                        f"client's own channel instead</a> <span "
                        f"class='muted'>Signing in here applies to this "
                        f"client only, and overrides the agency channel."
                        f"</span></p>")
    elif connected and channel:
        yt_note = (f"<p class='muted'>This client's own channel "
                   f"<b>{esc(channel)}</b> receives its uploads, overriding "
                   f"the agency channel. {unlisted}</p>")
    elif connected:
        yt_note = (f"<p class='muted'>A YouTube channel is connected. Its "
                   f"name did not come back from Google, so it is shown "
                   f"here as unavailable rather than guessed. {unlisted}</p>")
    elif connect_url:
        if reason:
            lead = f"No channel is connected: {esc(reason)}."
        elif half:
            lead = ("A YouTube sign in was recorded, but no channel was "
                    "attached to it, so an upload has nowhere to land.")
        else:
            lead = "No channel is connected yet."
        # Round 101d: when the recorded problem is that no channel EXISTS,
        # signing in again is not the fix; creating one is. The API cannot
        # create a channel (Google keeps that in its own UI), so the page
        # offers the door to YouTube's creation flow beside the sign in.
        create = ""
        if half or reason:
            # Through the AccountChooser, so Google asks WHICH account
            # first instead of silently using whoever is signed in.
            create = (" <a class='btn ghost' "
                      "href='https://accounts.google.com/AccountChooser"
                      "?continue=https%3A%2F%2Fwww.youtube.com%2F"
                      "create_channel' "
                      "target='_blank' rel='noopener'>Create a YouTube "
                      "channel</a>")
        yt_note = (f"<p class='ytconnect'><a class='btn' "
                   f"data-turbo='false' target='_blank' rel='noopener' "
                   f"href='{esc(connect_url, quote=True)}'>Sign in to "
                   f"YouTube</a>{create} <span class='muted'>{lead} Use a "
                   f"login that manages the channel that should receive "
                   f"uploads. Creating one opens in a new tab and Google "
                   f"asks which account should own the channel; pick the "
                   f"client's, then sign in here again.</span></p>")
    else:
        yt_note = ("<p class='muted'>No YouTube channel is connected, and "
                   "no sign in link is available for this workspace.</p>")

    def cell(value, prefix=""):
        return (prefix + esc(str(value))) if value else "&mdash;"

    def buttons(v):
        out = []
        if not v["youtube"] and connected:
            out.append(f"<button class='btn ghost' data-vpush='{esc(v['id'])}' "
                       f"data-channel='youtube'>Send to YouTube</button>")
        if v["youtube"] and not v["gads"]:
            out.append(f"<button class='btn ghost' data-vpush='{esc(v['id'])}' "
                       f"data-channel='gads'>Create Google Ads asset</button>")
        if not v["meta"]:
            out.append(f"<button class='btn ghost' data-vpush='{esc(v['id'])}' "
                       f"data-channel='meta'>Send to Meta</button>")
        return " ".join(out)

    rows = "".join(
        f"<tr><td>{esc(v['name'])}</td><td>{v['bytes'] / 1048576:,.1f} MB</td>"
        f"<td>{cell(v['youtube'])}</td>"
        f"<td>{cell(v['gads'] and 'in account')}</td>"
        f"<td>{cell(v['meta'], 'id ')}</td>"
        f"<td>{buttons(v)}</td></tr>"
        for v in video_rows) or \
        "<tr><td colspan='6' class='muted'>No video uploaded yet.</td></tr>"
    return (
        f"<div class='card'><h2>Video</h2>"
        f"{yt_note}"
        f"<p class='muted'>Google Ads video is a YouTube "
        f"reference (Google's rule: its own asset library uploads to a "
        f"linked channel underneath), so the order is YouTube first, then "
        f"the Ads asset. Meta takes the file directly.</p>"
        f"<form data-video-form><input type='file' "
        f"accept='video/mp4,video/quicktime' aria-label='Choose a video'> "
        f"<button class='btn ghost' type='submit'>Upload to the library"
        f"</button></form>"
        f"<form data-drive-import><input type='url' name='link' "
        f"placeholder='Paste a Google Drive folder or file link' "
        f"aria-label='Google Drive link' style='min-width:280px'> "
        f"<button class='btn ghost' type='submit'>Import from Drive"
        f"</button></form>"
        f"<p class='muted' style='font-size:.78rem'>A folder imports every "
        f"video in it (one subfolder level deep). The reporting service "
        f"reads it with its own account, so the folder must be shared with "
        f"that account; the import says the exact address if it is not.</p>"
        f"<div style='overflow-x:auto'><table><tr><th>Video</th><th>Size</th>"
        f"<th>YouTube</th><th>Google Ads</th><th>Meta</th><th></th></tr>"
        f"{rows}</table></div>"
        f"<p class='muted' data-video-status role='status'></p></div>")
