"""Video to the channels: YouTube as Google's carrier, round 8, 2026-09-10.

Jefe's direction, his words: Google Ads does have asset studios, and a
connected YouTube channel should allow the API transfer for video. Figure
out how to make it work, no excuses. This module is how it works, and the
mechanics are on the record because they are not obvious:

  * Google Ads has NO direct video file ingestion. Its own asset library
    UI uploads to YouTube under a linked channel and then references the
    video. The API path is the same two steps made explicit: put the file
    on a connected YouTube CHANNEL (Data API v3, resumable upload, privacy
    UNLISTED so nothing is published to subscribers), then create a
    `youtubeVideoAsset` in the Ads account referencing the video id.
  * The channel connection is its own consent, at TWO scopes (round 101,
    Jefe): the agency signs in once at `/admin/connect/youtube-agency`
    and that channel serves every client, present and future; a single
    client can override it at `/connect/youtube/<slug>`, which applies to
    that client alone. The override always wins. This mirrors how a large
    agency actually operates one upload channel, without the shared
    password that usually comes with it: the channel is a Brand Account
    and each operator keeps their own login.
  * Tokens are stored per scope under `youtube-refresh-<slug>`, with the
    agency's under the reserved slug `__agency__`. A client slug can
    never be `__agency__`, so the two cannot collide.
  * An unlisted video on the channel and a video asset in the account
    SERVE NOTHING by themselves. Both are still writes to systems
    September does not own, so both run the guards and land in the audit
    log like every other write, behind the same master switch.
"""

from __future__ import annotations

import hashlib
import json

from .. import branding, config
from . import guards
from .guards import WriteRefused, WriteRequest

UPLOAD_URL = ("https://www.googleapis.com/upload/youtube/v3/videos"
              "?uploadType=resumable&part=snippet,status")
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
COLLECTION = "youtube_video_uploads"
CHUNK = 8 * 1024 * 1024


class VideoChannelError(Exception):
    pass


AGENCY_SLUG = "__agency__"


def youtube_secret_name(slug: str) -> str:
    return f"youtube-refresh-{slug}"


_scope_cache: dict = {}
_SCOPE_TTL = 60.0


def forget_scope(slug: str = "") -> None:
    """Drop a cached resolution. The connect callback calls this, so a channel
    somebody just connected is live on the next page instead of a minute
    later. An empty slug clears everything, which is what an agency level
    connect changes."""
    if slug:
        _scope_cache.pop(slug, None)
    else:
        _scope_cache.clear()


def youtube_scope(slug: str) -> str:
    """Which connection serves this client: "client", "agency", or "".

    The client's own channel always wins, because a client who has gone to
    the trouble of connecting their channel means it. The agency channel is
    the default for everyone who has not. Resolution lives HERE and nowhere
    else, so the page that reports which channel is in use and the push
    that actually uses it can never disagree.

    Cached for a minute per slug. auth.get_secret caches a HIT for the
    process lifetime but a miss raises and is never cached, so the common
    case -- a client with no channel of its own -- made a Secret Manager
    call that fails by design on every render of two pages. The connect
    callback invalidates, so the one moment the answer changes is not the
    one moment this is stale. I have not profiled the call; it is a network
    round trip on the render path, which is the whole argument.
    """
    import time
    now = time.monotonic()
    hit = _scope_cache.get(slug)
    if hit and now - hit[0] < _SCOPE_TTL:
        return hit[1]
    from .. import auth
    found = ""
    for scope, name in (("client", slug), ("agency", AGENCY_SLUG)):
        if not name or (scope == "client" and name == AGENCY_SLUG):
            continue
        try:
            if (auth.get_secret(youtube_secret_name(name)) or "").strip():
                found = scope
                break
        except Exception:  # noqa: BLE001 - absent and unreadable are the same
            continue                       # question to the next scope
    _scope_cache[slug] = (now, found)
    return found


def youtube_access(slug: str) -> str:
    """An access token for the channel that serves this client, or a
    plain refusal naming the connect step."""
    import requests

    from .. import auth
    def _resolve():
        scope_ = youtube_scope(slug)
        if not scope_:
            return "", ""
        source = slug if scope_ == "client" else AGENCY_SLUG
        try:
            return scope_, auth.get_secret(youtube_secret_name(source))
        except Exception:  # noqa: BLE001 - the caller decides what this means
            return scope_, ""

    scope, refresh = _resolve()
    if scope and not refresh:
        # The cached resolution named a credential that is no longer
        # readable. Re-resolve once against the live store: a channel that
        # was disconnected should read as "connect one", not as a read
        # failure on something that is simply gone.
        forget_scope(slug)
        scope, refresh = _resolve()
    if not scope:
        raise VideoChannelError(
            "No YouTube channel is connected. Sign in once at the agency "
            "level to serve every client, or connect this client's own "
            "channel from its Creative library page.")
    if not refresh:
        raise VideoChannelError(
            f"The {scope} YouTube credential could not be read. Reconnect "
            f"the channel.")
    oauth = json.loads(auth.get_secret(config.SECRET_GOOGLE_OAUTH_CLIENT))
    tok = requests.post(TOKEN_URL, timeout=30, data={
        "client_id": oauth["client_id"], "client_secret": oauth["client_secret"],
        "refresh_token": refresh, "grant_type": "refresh_token"}).json()
    access = tok.get("access_token")
    if not access:
        raise VideoChannelError(
            f"The connected YouTube credential did not answer "
            f"({tok.get('error', 'unknown')}). Reconnect the "
            f"{scope} channel.")
    return access


def channel_of(access: str) -> dict:
    """{id, title} of the channel this token uploads to, for the record.

    On anything else, {"reason": <plain English why>}. Round 100d: this
    returned a bare {} for three different events -- the account owns no
    channel, the lookup was refused, the call never completed -- and the
    caller stored all three as "connected with no name". A sign in that
    cannot receive an upload then looked exactly like one that can. The
    three are now distinguishable, because the operator has to DO something
    different about each one.
    """
    import requests
    try:
        r = requests.get(CHANNELS_URL, timeout=30,
                         params={"part": "snippet", "mine": "true"},
                         headers={"Authorization": f"Bearer {access}"})
    except Exception as exc:  # noqa: BLE001 - the reason is the product here
        return {"reason": "the channel lookup could not be reached "
                          f"({exc.__class__.__name__})"}
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200:
        msg = ((body.get("error") or {}).get("message") or "").strip()
        return {"reason": f"the channel lookup was refused (HTTP {r.status_code}"
                          + (f": {msg}" if msg else "") + ")"}
    items = body.get("items") or []
    if not items:
        return {"reason": "this Google account has no YouTube channel, so "
                          "there is nowhere for an upload to land"}
    return {"id": items[0].get("id", ""),
            "title": ((items[0].get("snippet") or {}).get("title") or "")}


def upload_video(client: dict, reader, *, size: int, digest: str, name: str,
                 run_id: str = "", actor: str = "system",
                 dry_run: bool = True) -> dict:
    """Put one video on the connected channel, UNLISTED, guarded, audited,
    digest cached. `reader` yields the bytes (streamed, never held whole).
    Returns {"status", "video_id", "cached"}."""
    import requests

    from .. import store
    from . import audit

    slug = client.get("client_slug", "")
    db = store.db()
    key = f"{slug}:{digest}"
    try:
        snap = db.collection(COLLECTION).document(key).get()
        if snap.exists and (snap.to_dict() or {}).get("video_id"):
            return {"status": "CACHED",
                    "video_id": snap.to_dict()["video_id"], "cached": True}
    except Exception:  # noqa: BLE001
        pass

    req = WriteRequest(client=client, action="upload_youtube_video",
                       customer_id=str(client.get("gads_customer_id") or ""),
                       dry_run=dry_run, note=f"{name} ({size} bytes)")
    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id="",
                     action="upload_youtube_video", status="REFUSED",
                     payload={"digest": digest, "name": name, "bytes": size},
                     message=str(e), actor=actor)
        raise

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id="",
                     action="upload_youtube_video", status="DRY_RUN",
                     payload={"digest": digest, "name": name, "bytes": size},
                     message="not sent", actor=actor)
        return {"status": "DRY_RUN", "video_id": "", "cached": False}

    access = youtube_access(slug)
    # Round 120: a white label agency's upload is titled and described in its
    # own name; an unknown agency gets no name at all, never ours.
    maker = branding.for_client(client)
    start = requests.post(UPLOAD_URL, timeout=60, headers={
        "Authorization": f"Bearer {access}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(size),
        "X-Upload-Content-Type": "video/*",
    }, data=json.dumps({
        "snippet": {"title": str(name or branding.named(maker, "upload"))[:100],
                    "description": ((f"Uploaded by {maker} for advertising use. Unlisted.")
                                    if maker else "Uploaded for advertising use. Unlisted."),
                    "categoryId": "22"},
        # Unlisted: not listed, searchable or on the channel page -- but NOT
        # private either; anyone holding the link can watch. The UI says so.
        "status": {"privacyStatus": "unlisted",
                   "selfDeclaredMadeForKids": False},
    }))
    if start.status_code >= 400 or not start.headers.get("Location"):
        message = start.text[:400]
        audit.record(run_id=run_id, client_slug=slug, customer_id="",
                     action="upload_youtube_video", status="ERROR",
                     payload={"digest": digest, "name": name},
                     message=message, actor=actor)
        raise VideoChannelError(f"YouTube refused the upload session: {message}")

    session = start.headers["Location"]
    sent = 0
    for chunk in reader:
        end = sent + len(chunk) - 1
        put = requests.put(session, data=chunk, timeout=300, headers={
            "Content-Length": str(len(chunk)),
            "Content-Range": f"bytes {sent}-{end}/{size}"})
        sent = end + 1
        if put.status_code in (200, 201):
            video_id = (put.json() or {}).get("id", "")
            break
        if put.status_code != 308:
            message = put.text[:400]
            audit.record(run_id=run_id, client_slug=slug, customer_id="",
                         action="upload_youtube_video", status="ERROR",
                         payload={"digest": digest, "name": name,
                                  "sent": sent}, message=message, actor=actor)
            raise VideoChannelError(f"YouTube refused mid upload: {message}")
    else:
        raise VideoChannelError("The video stream ended before its declared "
                                "size; nothing was finalized.")
    if not video_id:
        raise VideoChannelError("YouTube returned no video id.")

    try:
        db.collection(COLLECTION).document(key).set({
            "client_slug": slug, "digest": digest, "video_id": video_id,
            "name": name, "bytes": size})
    except Exception:  # noqa: BLE001
        pass
    audit.record(run_id=run_id, client_slug=slug, customer_id="",
                 action="upload_youtube_video", status="APPLIED",
                 resource_names=[video_id],
                 payload={"digest": digest, "name": name, "bytes": size},
                 message="unlisted on the connected channel; serves nothing "
                         "by itself", actor=actor)
    return {"status": "APPLIED", "video_id": video_id, "cached": False}
