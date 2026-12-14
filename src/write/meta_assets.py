"""Meta ad account creative from September's library. Round 7, 2026-09-10.

Jefe's direction: creative uploaded to the library should be able to reach
the Meta ad account too, permission aware, with the person choosing which
channels receive it. This module is the Meta half of that bridge, shaped
exactly like gads_assets.py so a reviewer who has read one has read both.

Facts this module is built on, stated so nobody relearns them:

  * The upload surface is the MARKETING API (`act_<id>/adimages`), not the
    Ad Library API -- that one is Meta's transparency and research surface
    and cannot upload anything.
  * Permission is the account's, not September's: the resolved token (the
    same three mode resolution reporting uses -- agency system user, pooled
    user, per client) must hold ads management on the specific account, and
    Meta's refusal is the authoritative answer. This module surfaces that
    refusal in plain words instead of guessing beforehand.
  * An image in the account's library SERVES NOTHING by itself. Like a
    paused campaign, it sits until a human builds an ad with it. That is
    what makes this a safe write; it is still a write, so it runs the
    guards and lands in the audit log like every other one.

Caching by content digest, per account, in Firestore -- a re-push or a
retry reuses Meta's image hash instead of uploading a copy.
"""

from __future__ import annotations

import base64
import hashlib
import json

from .. import config
from . import guards
from .guards import WriteRefused, WriteRequest

GRAPH = "https://graph.facebook.com"
COLLECTION = "meta_image_assets"


class MetaAssetError(Exception):
    pass


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _account(client: dict) -> str:
    return str(client.get("meta_ad_account_id") or "").replace("act_", "").replace("-", "")


def _cache_key(account: str, digest: str) -> str:
    return f"{account}:{digest}"


def _plain_error(body: str) -> str:
    """Meta's error message and, when it is a permission refusal, plain
    words about what that means. code 200/10 and OAuthException are Meta's
    permission family; the caller shows this to the person deciding."""
    try:
        err = (json.loads(body).get("error") or {})
    except ValueError:
        return body[:300]
    message = str(err.get("message") or body[:200])
    if err.get("code") in (200, 10, 190) or err.get("type") == "OAuthException":
        return (f"Meta refused the upload as a permission matter: {message} "
                f"The connected token needs ads management on this ad "
                f"account; grant it in Business Manager and try again.")
    return message[:400]


VIDEO_COLLECTION = "meta_video_assets"
VIDEO_CHUNK = 4 * 1024 * 1024


def upload_video(client: dict, reader, *, size: int, digest: str, name: str,
                 run_id: str = "", actor: str = "system",
                 dry_run: bool = True) -> dict:
    """Put one video in the Meta ad account's library through the Marketing
    API's chunked upload (start, transfer, finish), guarded, audited,
    digest cached. `reader` yields bytes. A video in the account library
    serves nothing until a person builds an ad with it.
    Returns {"status", "video_id", "cached"}."""
    import requests

    from .. import auth
    from .. import store
    from . import audit

    account = _account(client)
    slug = client.get("client_slug", "")
    if not account:
        raise MetaAssetError(f"No meta_ad_account_id on the registry row for {slug}")

    db = store.db()
    key = _cache_key(account, digest)
    try:
        snap = db.collection(VIDEO_COLLECTION).document(key).get()
        if snap.exists and (snap.to_dict() or {}).get("video_id"):
            return {"status": "CACHED",
                    "video_id": snap.to_dict()["video_id"], "cached": True}
    except Exception:  # noqa: BLE001
        pass

    req = WriteRequest(client=client, action="upload_meta_video",
                       customer_id=account, dry_run=dry_run,
                       note=f"{name} ({size} bytes)")
    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_video", status="REFUSED",
                     payload={"digest": digest, "name": name, "bytes": size},
                     message=str(e), actor=actor)
        raise

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_video", status="DRY_RUN",
                     payload={"digest": digest, "name": name, "bytes": size},
                     message="not sent", actor=actor)
        return {"status": "DRY_RUN", "video_id": "", "cached": False}

    token = auth.meta_token(client)
    url = f"{GRAPH}/{config.META_API_VERSION}/act_{account}/advideos"

    def refused(response, phase):
        message = _plain_error(response.text)
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_video", status="ERROR",
                     payload={"digest": digest, "name": name, "phase": phase},
                     message=message, actor=actor)
        raise MetaAssetError(f"Meta refused the video ({phase}): {message}")

    def post(phase, **kw):
        # Audit src06-6: a send that got no answer still lands in write_log.
        # After the finish call Meta may hold the video, so that one is
        # UNKNOWN; a failed start or chunk leaves no video, so ERROR.
        try:
            return requests.post(url, **kw)
        except requests.RequestException as exc:
            audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                         action="upload_meta_video",
                         status="UNKNOWN" if phase == "finish" else "ERROR",
                         payload={"digest": digest, "name": name, "phase": phase},
                         message=f"no answer from Meta ({phase}): {type(exc).__name__}",
                         actor=actor)
            raise

    start = post("start", timeout=60, data={
        "access_token": token, "upload_phase": "start",
        "file_size": str(size)})
    if start.status_code >= 400:
        refused(start, "start")
    opened = start.json()
    session = opened.get("upload_session_id")
    offset = int(opened.get("start_offset") or 0)
    video_id = opened.get("video_id", "")

    pending = b""
    for chunk in reader:
        pending += chunk
        while len(pending) >= VIDEO_CHUNK:
            piece, pending = pending[:VIDEO_CHUNK], pending[VIDEO_CHUNK:]
            r = post("transfer", timeout=300,
                     data={"access_token": token,
                           "upload_phase": "transfer",
                           "upload_session_id": session,
                           "start_offset": str(offset)},
                     files={"video_file_chunk": ("chunk", piece)})
            if r.status_code >= 400:
                refused(r, "transfer")
            try:
                offset = int(r.json().get("start_offset"))
            except (TypeError, ValueError):
                offset += len(piece)
    if pending:
        r = post("transfer", timeout=300,
                 data={"access_token": token,
                       "upload_phase": "transfer",
                       "upload_session_id": session,
                       "start_offset": str(offset)},
                 files={"video_file_chunk": ("chunk", pending)})
        if r.status_code >= 400:
            refused(r, "transfer")

    finish = post("finish", timeout=120, data={
        "access_token": token, "upload_phase": "finish",
        "upload_session_id": session,
        "title": str(name or digest[:12])[:100]})
    if finish.status_code >= 400:
        refused(finish, "finish")
    if not video_id:
        video_id = str(finish.json().get("video_id") or "")
    if not video_id:
        raise MetaAssetError("Meta returned no video id for the upload.")

    try:
        db.collection(VIDEO_COLLECTION).document(key).set({
            "account": account, "digest": digest, "video_id": video_id,
            "client_slug": slug, "name": name, "bytes": size})
    except Exception:  # noqa: BLE001
        pass
    audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                 action="upload_meta_video", status="APPLIED",
                 resource_names=[video_id],
                 payload={"digest": digest, "name": name, "bytes": size},
                 message="video in the account library; serves nothing by "
                         "itself", actor=actor)
    return {"status": "APPLIED", "video_id": video_id, "cached": False}


def upload_image(client: dict, data: bytes, name: str, *, run_id: str = "",
                 actor: str = "system", dry_run: bool = True) -> dict:
    """Put one image into the Meta ad account's image library, guarded,
    audited, digest cached. Returns {"status", "hash", "cached"}."""
    import requests

    from .. import auth
    from .. import store
    from . import audit

    account = _account(client)
    slug = client.get("client_slug", "")
    if not account:
        raise MetaAssetError(f"No meta_ad_account_id on the registry row for {slug}")
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise MetaAssetError("The image has no bytes.")
    digest = _digest(bytes(data))

    db = store.db()
    try:
        snap = db.collection(COLLECTION).document(_cache_key(account, digest)).get()
        if snap.exists:
            held = snap.to_dict() or {}
            if held.get("image_hash"):
                return {"status": "CACHED", "hash": held["image_hash"],
                        "cached": True}
    except Exception:  # noqa: BLE001 - a cache miss is never an error
        pass

    req = WriteRequest(client=client, action="upload_meta_image",
                       customer_id=account, dry_run=dry_run,
                       note=f"{name} ({len(data)} bytes)")
    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_image", status="REFUSED",
                     payload={"digest": digest, "name": name},
                     message=str(e), actor=actor)
        raise

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_image", status="DRY_RUN",
                     payload={"digest": digest, "name": name},
                     message="not sent", actor=actor)
        return {"status": "DRY_RUN", "hash": "", "cached": False}

    url = f"{GRAPH}/{config.META_API_VERSION}/act_{account}/adimages"
    token = auth.meta_token(client)
    try:
        response = requests.post(url, data={
            "access_token": token,
            "bytes": base64.b64encode(bytes(data)).decode("ascii"),
            "name": str(name or digest[:12])[:100],
        }, timeout=120)
    except requests.RequestException as exc:
        # Audit src06-6: no answer does not say the image is not in the
        # library, so the attempt is on record as UNKNOWN.
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_image", status="UNKNOWN",
                     payload={"digest": digest, "name": name},
                     message=f"no answer from Meta: {type(exc).__name__}",
                     actor=actor)
        raise
    if response.status_code >= 400:
        message = _plain_error(response.text)
        audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                     action="upload_meta_image", status="ERROR",
                     payload={"digest": digest, "name": name},
                     message=message, actor=actor)
        raise MetaAssetError(message)

    images = (response.json().get("images") or {})
    image_hash = next((v.get("hash") for v in images.values()
                       if isinstance(v, dict) and v.get("hash")), "")
    if not image_hash:
        raise MetaAssetError("Meta returned no image hash for the upload.")
    try:
        db.collection(COLLECTION).document(_cache_key(account, digest)).set({
            "account": account, "digest": digest, "image_hash": image_hash,
            "client_slug": slug, "name": name})
    except Exception:  # noqa: BLE001 - the upload succeeded; cache is comfort
        pass
    audit.record(run_id=run_id, client_slug=slug, customer_id=account,
                 action="upload_meta_image", status="APPLIED",
                 resource_names=[image_hash],
                 payload={"digest": digest, "name": name},
                 message="image in the account library; serves nothing by itself",
                 actor=actor)
    return {"status": "APPLIED", "hash": image_hash, "cached": False}
