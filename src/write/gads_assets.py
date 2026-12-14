"""Google Ads image assets from September's private media library.

2026-09-10 (round 6). The Studio's media library stores decoded, verified
image bytes on September's side. A Google Ads campaign links image ASSETS,
which exist only inside the client's Ads account. This module is the bridge,
and it is a write module on purpose: creating an asset is a real account
mutation, so it runs under the same switch, registry opt-in and audit as a
campaign build. There is no "just uploading an image" path around the guards.

Caching by content digest. The cache key is (customer_id, sha256 of the
bytes) in Firestore, so publishing a second campaign with the same logo
reuses the asset instead of littering the client's library with copies, and
so a publish retry after a timeout cannot double-upload. Google itself
refuses byte-identical duplicates by pointing at the existing asset; when it
does, that existing resource name is adopted and cached rather than treated
as a failure, because "this already exists" is success for an ensure.
"""

from __future__ import annotations

import base64
import hashlib
import json

from .. import branding, config
from . import guards
from .guards import WriteRefused, WriteRequest

GADS_BASE = "https://googleads.googleapis.com"
COLLECTION = "gads_image_assets"


class AssetError(Exception):
    """An image or video asset was not uploaded. Round 772: `plain`, when
    given, says it for the person at the screen (see guards.WriteRefused)."""

    def __init__(self, *args, plain=None):
        super().__init__(*args)
        self.plain = plain if isinstance(plain, str) and plain.strip() else None


def _plain_refusal(what: str, name: str, resp) -> str:
    """Round 772 (review R772-1, R772-2). The sentence the person reads when
    Google did not take an image or a video: Google's own reasons only, never
    the raw body (manage.google_reasons, as the writers do since round 767),
    and a server error is said as one, not as a refusal. The raw body stays in
    str(exc) and on the audit row for staff."""
    code = getattr(resp, "status_code", 0)
    label = " ".join(str(name or "").split())[:80]
    if isinstance(code, int) and code >= 500:
        return (f"Google did not finish uploading the {what} {label!r} (HTTP {code}), so the campaign was "
                "not created. Publish again in a few minutes.")
    try:
        from .manage import google_reasons
        reasons = google_reasons(str(getattr(resp, "text", "") or ""))
    except Exception:  # noqa: BLE001 - the sentence never fails the refusal
        reasons = ""
    if reasons:
        return f"Google refused the {what} {label!r}: {reasons} The campaign was not created."
    return (f"Google refused the {what} {label!r} (HTTP {code}) and gave no reason that could be read. "
            "The campaign was not created.")


def _lost(exc) -> str:
    """Round 773 (SRC05-1): the row's words for an upload whose answer was lost."""
    return (f"Google did not answer ({type(exc).__name__}). The asset may or may not have been "
            "created; the next publish finds it by its digest or name.")


def _unanswered_code(code) -> bool:
    """Round 891 (circles audit Nov 21, rank 10): an HTTP answer that does not say whether the asset was
    created: any 5xx, or a 4xx the Search writer treats as a lost answer (manage.UNANSWERED: 408, 499).
    The conversion action writer reads it the same way since round 813."""
    if not isinstance(code, int):
        return False
    if code >= 500:
        return True
    try:
        from .manage import UNANSWERED
    except Exception:  # noqa: BLE001 - the known list, if manage cannot be read
        UNANSWERED = (408, 499)
    return code in UNANSWERED


def _refused_or_unknown(resp) -> str:
    """Round 891: the write log status of an upload Google answered with an error: UNKNOWN when the
    answer does not say what happened (the asset may exist; the next publish finds it by its digest or
    name), ERROR for a real refusal."""
    return "UNKNOWN" if _unanswered_code(getattr(resp, "status_code", None)) else "ERROR"


def _answered_words(resp, body: str) -> str:
    """Round 891: the row's words. A refusal keeps Google's body as before; an answer that does not say
    what happened says so first, then keeps the body for staff."""
    if not _unanswered_code(getattr(resp, "status_code", None)):
        return body
    return (f"Google answered HTTP {getattr(resp, 'status_code', '')}, which does not say whether the asset "
            "was created; the next publish finds it by its digest or name. " + str(body or ""))[:1500]


def _partial(audit, *, run_id, slug, customer_id, action, created, payload, actor, what):
    # payload names the created items only, in the order of `created`.
    """Round 773 (SRC05-1): an upload that stopped part way still leaves an
    APPLIED row for every asset Google really created before it stopped, so
    the write log never loses one. Nothing when none was created."""
    if created:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action=action, status="APPLIED", resource_names=list(created),
                     payload=payload, message=f"{len(created)} {what} created before the upload stopped",
                     actor=actor)


PLAIN_NO_ACCOUNT = ("This client has no Google Ads account on record, so nothing was uploaded "
                    "and the campaign was not created. Connect Google Ads for this client, then publish again.")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cache_key(customer_id: str, digest: str) -> str:
    return f"{customer_id}:{digest}"


def _cached(db, customer_id: str, digest: str) -> str:
    try:
        snap = db.collection(COLLECTION).document(_cache_key(customer_id, digest)).get()
        if snap.exists:
            return str((snap.to_dict() or {}).get("resource_name") or "")
    except Exception:  # noqa: BLE001 - a cache miss is never an error
        pass
    return ""


def _remember(db, customer_id: str, digest: str, resource_name: str,
              slug: str, name: str) -> None:
    try:
        db.collection(COLLECTION).document(_cache_key(customer_id, digest)).set({
            "customer_id": customer_id, "digest": digest,
            "resource_name": resource_name, "client_slug": slug, "name": name,
        })
    except Exception:  # noqa: BLE001 - the asset exists; the cache is a convenience
        pass


def _existing_from_duplicate_error(body: str) -> str:
    """Google's DUPLICATE_ASSET details name the asset that already exists.

    Best effort by design: parsed from the error JSON when present, empty
    when not, and an empty answer means the caller raises the original error
    rather than guessing.
    """
    try:
        doc = json.loads(body)
    except ValueError:
        return ""

    found: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("existingAsset", "duplicateAsset") and isinstance(value, str):
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(doc)
    return found[0] if found else ""


def ensure_video_assets(client: dict, videos: list, *, run_id: str = "",
                        actor: str = "system", dry_run: bool = True) -> dict:
    """Return {youtube_id: asset resource name}, creating what is missing.

    Round 8: Google Ads video assets REFERENCE YouTube videos -- there is
    no file ingestion on this API, which is why the library's video flow
    goes through the connected channel first (src/write/video_channels.py).
    videos is a list of {"youtube_id": str, "name": str}. Guarded and
    audited like every write; an asset serves nothing by itself.
    """
    import requests

    from .. import auth
    from .. import store
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise AssetError(f"No gads_customer_id on the registry row for {slug}", plain=PLAIN_NO_ACCOUNT)

    db = store.db()
    resolved: dict[str, str] = {}
    missing = []
    for video in videos:
        yid = str(video.get("youtube_id") or "").strip()
        if not yid:
            raise AssetError("A video without a YouTube id cannot become an "
                             "Ads asset; upload it to the channel first.")
        existing = _cached(db, customer_id, f"yt:{yid}")
        if existing:
            resolved[yid] = existing
        else:
            missing.append({"youtube_id": yid,
                            "name": str(video.get("name") or yid)})
    if not missing:
        return {"status": "CACHED", "assets": resolved, "created": []}

    req = WriteRequest(client=client, action="create_video_asset",
                       customer_id=customer_id, dry_run=dry_run,
                       note=f"{len(missing)} video assets")
    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_video_asset", status="REFUSED",
                     payload={"videos": [m["youtube_id"] for m in missing]},
                     message=str(e), actor=actor)
        raise

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_video_asset", status="DRY_RUN",
                     payload={"videos": [m["youtube_id"] for m in missing]},
                     message="not sent", actor=actor)
        return {"status": "DRY_RUN", "assets": resolved, "created": [],
                "pending": [m["youtube_id"] for m in missing]}

    url = (f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}"
           f"/assets:mutate")
    headers = auth.google_ads_headers(client)
    created = []
    # Round 120: named for the agency under white label, never for us.
    maker = branding.for_client(client)
    made: list = []   # round 773: the ids of the videos in `created`, in order
    try:
        for m in missing:
            body = {"operations": [{"create": {
                "name": branding.named(maker, f"video {m['name'][:40]} {m['youtube_id']}"),
                "youtubeVideoAsset": {"youtubeVideoId": m["youtube_id"]},
            }}]}
            try:
                resp = requests.post(url, headers=headers, data=json.dumps(body),
                                     timeout=120)
            except Exception as exc:  # noqa: BLE001 - round 773: a lost answer is recorded, then raised as before
                audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                             action="create_video_asset", status="UNKNOWN",
                             payload={"video": m["youtube_id"]}, message=_lost(exc), actor=actor)
                raise
            if resp.status_code >= 400:
                existing = _existing_from_duplicate_error(resp.text)
                if existing:
                    resolved[m["youtube_id"]] = existing
                    _remember(db, customer_id, f"yt:{m['youtube_id']}", existing,
                              slug, m["name"])
                    continue
                msg = resp.text[:1500]
                audit.record(run_id=run_id, client_slug=slug,
                             customer_id=customer_id, action="create_video_asset",
                             status=_refused_or_unknown(resp),
                             payload={"video": m["youtube_id"]},
                             message=_answered_words(resp, msg), actor=actor)
                raise AssetError(f"Google refused the video asset for "
                                 f"{m['youtube_id']}: {msg}",
                                 plain=_plain_refusal("video", m.get("name") or m["youtube_id"], resp))
            try:
                results = resp.json().get("results", [])
                rn = results[0].get("resourceName") if results else ""
            except Exception:  # noqa: BLE001 - an unreadable 200 is a lost answer
                rn = ""
            if not rn:
                audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                             action="create_video_asset", status="UNKNOWN",
                             payload={"video": m["youtube_id"]},
                             message="Google answered without the asset's name; it may or may not have been created.",
                             actor=actor)
                raise AssetError("Google returned no resource name for the "
                                 "video asset.")
            resolved[m["youtube_id"]] = rn
            created.append(rn)
            made.append(m["youtube_id"])
            _remember(db, customer_id, f"yt:{m['youtube_id']}", rn, slug, m["name"])
    except BaseException:
        # Round 773 (SRC05-1, review R773-2): every way out of the loop keeps
        # a row for each asset Google already created.
        _partial(audit, run_id=run_id, slug=slug, customer_id=customer_id, action="create_video_asset",
                 created=created, payload={"videos": list(made)}, actor=actor, what="video assets")
        raise

    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action="create_video_asset", status="APPLIED",
                 resource_names=created,
                 payload={"videos": [m["youtube_id"] for m in missing]},
                 message=f"{len(created)} video assets created", actor=actor)
    return {"status": "APPLIED", "assets": resolved, "created": created}


def ensure_image_assets(client: dict, images: list, *, run_id: str = "",
                        actor: str = "system", dry_run: bool = True) -> dict:
    """Return {digest: asset resource name} for every image, creating what is
    missing. images is a list of {"data": bytes, "name": str}.

    Guarded and audited like every write. dry_run=True resolves what the
    cache already knows and reports what WOULD be created, without sending;
    resource names for uncreated assets are absent, never invented.
    """
    import requests

    from .. import auth
    from .. import store
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise AssetError(f"No gads_customer_id on the registry row for {slug}", plain=PLAIN_NO_ACCOUNT)

    db = store.db()
    resolved: dict[str, str] = {}
    missing: list[dict] = []
    for image in images:
        data = image.get("data") or b""
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise AssetError(f"Image {image.get('name')!r} has no bytes.")
        digest = _digest(bytes(data))
        existing = _cached(db, customer_id, digest)
        if existing:
            resolved[digest] = existing
        else:
            missing.append({"digest": digest, "data": bytes(data),
                            "name": str(image.get("name") or digest[:12])})

    if not missing:
        return {"status": "CACHED", "assets": resolved, "created": []}

    maker = branding.for_client(client)
    ops = [{"assetOperation": {"create": {
        # The digest in the name keeps retries collision-free and makes the
        # asset traceable back to the library entry without exposing anything.
        "name": branding.named(maker, f"{m['name'][:40]} {m['digest'][:8]}"),
        "imageAsset": {"data": base64.b64encode(m["data"]).decode("ascii")},
    }}} for m in missing]

    req = WriteRequest(client=client, action="create_image_asset",
                       customer_id=customer_id, operations=ops, dry_run=dry_run,
                       note=f"{len(missing)} image assets")
    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_image_asset", status="REFUSED",
                     payload={"count": len(missing),
                              "digests": [m["digest"] for m in missing]},
                     message=str(e), actor=actor)
        raise

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_image_asset", status="DRY_RUN",
                     payload={"count": len(missing),
                              "digests": [m["digest"] for m in missing]},
                     message=f"{len(missing)} image assets, not sent", actor=actor)
        return {"status": "DRY_RUN", "assets": resolved,
                "created": [], "pending": [m["digest"] for m in missing]}

    url = (f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}"
           f"/assets:mutate")
    headers = auth.google_ads_headers(client)
    created: list[str] = []

    # One request per asset, deliberately. A batch is atomic, and "four of
    # five images uploaded" is a better place to resume from than "the batch
    # rolled back because image five was 30 bytes over a policy limit" --
    # assets are independent resources with no links between them, so the
    # atomicity argument that binds a campaign build does not apply here.
    maker = branding.for_client(client)
    made: list = []   # round 773: the digests of the images in `created`, in order
    try:
        for m in missing:
            op = {"operations": [{"create": {
                "name": branding.named(maker, f"{m['name'][:40]} {m['digest'][:8]}"),
                "imageAsset": {"data": base64.b64encode(m["data"]).decode("ascii")},
            }}]}
            try:
                resp = requests.post(url, headers=headers, data=json.dumps(op), timeout=120)
            except Exception as exc:  # noqa: BLE001 - round 773: a lost answer is recorded, then raised as before
                audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                             action="create_image_asset", status="UNKNOWN",
                             payload={"digest": m["digest"], "name": m["name"]}, message=_lost(exc), actor=actor)
                raise
            if resp.status_code >= 400:
                existing = _existing_from_duplicate_error(resp.text)
                if existing:
                    resolved[m["digest"]] = existing
                    _remember(db, customer_id, m["digest"], existing, slug, m["name"])
                    continue
                msg = resp.text[:1500]
                audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                             action="create_image_asset",
                             status=_refused_or_unknown(resp),
                             payload={"digest": m["digest"], "name": m["name"]},
                             message=_answered_words(resp, msg), actor=actor)
                raise AssetError(f"Google refused image asset {m['name']!r}: {msg}",
                                 plain=_plain_refusal("image", m["name"], resp))
            try:
                results = resp.json().get("results", [])
                rn = results[0].get("resourceName") if results else ""
            except Exception:  # noqa: BLE001 - an unreadable 200 is a lost answer
                rn = ""
            if not rn:
                audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                             action="create_image_asset", status="UNKNOWN",
                             payload={"digest": m["digest"], "name": m["name"]},
                             message="Google answered without the asset's name; it may or may not have been created.",
                             actor=actor)
                raise AssetError(f"Google returned no resource name for {m['name']!r}.")
            resolved[m["digest"]] = rn
            created.append(rn)
            made.append(m["digest"])
            _remember(db, customer_id, m["digest"], rn, slug, m["name"])
    except BaseException:
        # Round 773 (SRC05-1, review R773-2): every way out of the loop keeps
        # a row for each asset Google already created.
        _partial(audit, run_id=run_id, slug=slug, customer_id=customer_id, action="create_image_asset",
                 created=created, payload={"count": len(made), "digests": list(made)}, actor=actor,
                 what="image assets")
        raise

    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action="create_image_asset", status="APPLIED",
                 resource_names=created,
                 payload={"count": len(missing),
                          "digests": [m["digest"] for m in missing]},
                 message=f"{len(created)} image assets created, "
                         f"{len(missing) - len(created)} already existed",
                 actor=actor)
    return {"status": "APPLIED", "assets": resolved, "created": created}
