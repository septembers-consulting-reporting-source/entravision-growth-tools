"""Which ads use which Studio asset (round 132, WS-E: L34, L73).

The library keeps each uploaded image (studio_media) and video
(studio_videos) with what a push left on it: the Google Ads asset
(resource_name for an image, gads_asset for a video, which references the
video's youtube_id on the connected channel), the Meta image hash
(meta_image_hash) and the Meta video id (meta_video_id). Nothing mapped them
to the ads that use them. This module does, by reading the accounts:

  Google   ad_group_ad_asset_view (an ad that holds the asset),
           asset_group_asset (a Performance Max asset group),
           ad_group_asset and campaign_asset (a link made at the ad group or
           the campaign, for example a YouTube video linked through Manage)
  Meta     the account's ads whose creative carries the image hash or the
           video id

Every consuming ad (or asset group, or link) is its own consumer with its
own scope: one video in two ads is two consumers, measured separately. A
total over an asset's consumers counts each distinct resource once, and is
withheld when one consumer sits inside another (a campaign link and an ad in
that campaign), because the same spend would be counted twice. Money stays
in its account's currency; two currencies are never added.

An asset no ad uses has no consumers and no result: nothing here invents a
figure for it. A read that could not run says so and claims nothing.

Reads only. A client that reads only some campaigns of a shared account gets
no live read of that account at all (src/accounts.write_refusal).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

MEDIA = "studio_media"
VIDEOS = "studio_videos"
VERSIONS_MAX = 100
META_ADS_LIMIT = 500
CHANGE_HISTORY_DAYS = 29
_ASSET = re.compile(r"customers/(\d+)/assets/(\d+)")
_GOOGLE_VIEWS = ("ad_group_ad_asset_view", "asset_group_asset", "ad_group_asset", "campaign_asset")
PLATFORM_LABEL = {"google": "Google Ads", "meta": "Meta"}
UNUSED = "No ad uses this asset, so it has no result."


class Unreadable(RuntimeError):
    """A read that did not answer. Never an empty result."""


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def refusal(client: dict, platform: str) -> str:
    """Why this client may not read this platform's account live, or ""."""
    try:
        from src import accounts
    except ImportError:  # pragma: no cover - package layout
        import accounts  # type: ignore
    try:
        return accounts.write_refusal(client or {}, "gads" if platform == "google" else "meta")
    except Exception as exc:  # noqa: BLE001 - an unreadable scope refuses
        return f"The account scope could not be read ({type(exc).__name__})."


# ------------------------------------------------------------------ the library

def lineage_id(kind: str, doc_id: str, sha: str = "") -> str:
    """The asset version: the library document and the bytes it holds (a
    crop is a new document, so a new version)."""
    return f"{kind}:{doc_id}:{str(sha or '')[:12] or 'unhashed'}"


def version_of(kind: str, doc_id: str, meta: dict) -> dict:
    meta = meta or {}
    google = str((meta.get("resource_name") if kind == "image" else meta.get("gads_asset")) or "")
    return {"id": lineage_id(kind, doc_id, meta.get("sha256")), "kind": kind, "doc": str(doc_id),
            "name": str(meta.get("name") or doc_id)[:120], "sha256": str(meta.get("sha256") or ""),
            "google": google if _ASSET.fullmatch(google) else "",
            "youtube": str(meta.get("youtube_id") or "") if kind == "video" else "",
            "meta_image_hash": str(meta.get("meta_image_hash") or "") if kind == "image" else "",
            "meta_video_id": _digits(meta.get("meta_video_id")) if kind == "video" else "",
            "crop_of": str(meta.get("crop_of") or ""), "created_at": meta.get("created_at")}


def _stream(col, limit):
    try:
        return col.limit(limit).stream()
    except AttributeError:
        return list(col.stream())[:limit]


def versions(db, slug: str) -> list:
    """Every library image and video as an asset version, bounded."""
    root = db.collection("clients").document(slug)
    out = []
    for kind, name in (("image", MEDIA), ("video", VIDEOS)):
        for snap in _stream(root.collection(name), VERSIONS_MAX):
            out.append(version_of(kind, snap.id, snap.to_dict() or {}))
    return out


def platform_refs(version: dict) -> dict:
    """What each platform knows the asset by. Empty for a library copy that
    was never pushed anywhere."""
    v = version or {}
    out = {}
    if v.get("google"):
        out["google"] = v["google"]
    if v.get("meta_image_hash") or v.get("meta_video_id"):
        out["meta"] = {"image_hash": v.get("meta_image_hash") or "", "video_id": v.get("meta_video_id") or ""}
    return out


# ------------------------------------------------------------------ Google

def _quoted(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


def google_queries(assets) -> list:
    """(view, GAQL) for the four places a Google asset can serve."""
    names = sorted({a for a in assets if _ASSET.fullmatch(str(a))})
    if not names:
        return []
    q = _quoted(names)
    return [
        ("ad_group_ad_asset_view",
         "SELECT ad_group_ad_asset_view.asset, ad_group_ad_asset_view.field_type, ad_group_ad_asset_view.enabled, "
         "ad_group_ad.resource_name, ad_group_ad.ad.id, ad_group_ad.status, ad_group.id, campaign.id "
         f"FROM ad_group_ad_asset_view WHERE ad_group_ad_asset_view.asset IN ({q}) "
         "AND ad_group_ad.status != 'REMOVED'"),
        ("asset_group_asset",
         "SELECT asset_group_asset.resource_name, asset_group_asset.asset, asset_group_asset.field_type, "
         "asset_group_asset.status, asset_group.resource_name, asset_group.id, asset_group.status, campaign.id "
         f"FROM asset_group_asset WHERE asset_group_asset.asset IN ({q}) AND asset_group_asset.status != 'REMOVED'"),
        ("ad_group_asset",
         "SELECT ad_group_asset.resource_name, ad_group_asset.asset, ad_group_asset.field_type, "
         "ad_group_asset.status, ad_group.id, campaign.id "
         f"FROM ad_group_asset WHERE ad_group_asset.asset IN ({q}) AND ad_group_asset.status != 'REMOVED'"),
        ("campaign_asset",
         "SELECT campaign_asset.resource_name, campaign_asset.asset, campaign_asset.field_type, "
         "campaign_asset.status, campaign.id "
         f"FROM campaign_asset WHERE campaign_asset.asset IN ({q}) AND campaign_asset.status != 'REMOVED'"),
    ]


def change_history_query(today: dt.date) -> str:
    start = today - dt.timedelta(days=CHANGE_HISTORY_DAYS)
    return ("SELECT change_event.change_date_time, change_event.change_resource_name, "
            "change_event.change_resource_type FROM change_event "
            f"WHERE change_event.change_date_time BETWEEN '{start.isoformat()}' AND '{today.isoformat()}' "
            "AND change_event.change_resource_type IN ('AD_GROUP_AD', 'AD_GROUP_ASSET', 'CAMPAIGN_ASSET', "
            "'ASSET_GROUP_ASSET') AND change_event.resource_change_operation = 'CREATE' "
            "ORDER BY change_event.change_date_time DESC LIMIT 5000")


def _google_consumer(view: str, row: dict) -> tuple:
    """(asset resource, consumer) from one row of a Google view."""
    camp = str((row.get("campaign") or {}).get("id") or "")
    group = str((row.get("adGroup") or {}).get("id") or "")
    if view == "ad_group_ad_asset_view":
        v, ad = row.get("adGroupAdAssetView") or {}, row.get("adGroupAd") or {}
        ref = str(ad.get("resourceName") or "")
        status = str(ad.get("status") or "")
        return str(v.get("asset") or ""), {
            "platform": "google", "ref": ref, "link": ref, "via": view, "field_types": [str(v.get("fieldType") or "")],
            "status": status, "live": status == "ENABLED" and v.get("enabled") is not False,
            "campaign_id": camp, "ad_group_id": group, "ad_id": str((ad.get("ad") or {}).get("id") or ""),
            "container": {"entity": "ad_group", "id": group}, "own": {"entity": "ad_group_ad", "ref": ref},
            "label": f"ad {str((ad.get('ad') or {}).get('id') or ref.rsplit('~', 1)[-1])} in ad group {group}"}
    if view == "asset_group_asset":
        link, grp = row.get("assetGroupAsset") or {}, row.get("assetGroup") or {}
        ref = str(grp.get("resourceName") or "")
        status = str(grp.get("status") or link.get("status") or "")
        return str(link.get("asset") or ""), {
            "platform": "google", "ref": ref, "link": str(link.get("resourceName") or ""), "via": view,
            "field_types": [str(link.get("fieldType") or "")], "status": status,
            "live": status == "ENABLED" and str(link.get("status") or "ENABLED") == "ENABLED",
            "campaign_id": camp, "ad_group_id": "", "asset_group_id": str(grp.get("id") or ""), "ad_id": "",
            "container": {"entity": "campaign", "id": camp}, "own": {"entity": "asset_group", "ref": ref},
            "label": f"asset group {grp.get('id') or ''} in campaign {camp}"}
    if view == "ad_group_asset":
        link = row.get("adGroupAsset") or {}
        ref = str(link.get("resourceName") or "")
        status = str(link.get("status") or "")
        return str(link.get("asset") or ""), {
            "platform": "google", "ref": ref, "link": ref, "via": view, "field_types": [str(link.get("fieldType") or "")],
            "status": status, "live": status == "ENABLED", "campaign_id": camp, "ad_group_id": group, "ad_id": "",
            "container": {"entity": "ad_group", "id": group}, "own": {"entity": "ad_group", "id": group},
            "label": f"linked to ad group {group}"}
    link = row.get("campaignAsset") or {}
    ref = str(link.get("resourceName") or "")
    status = str(link.get("status") or "")
    return str(link.get("asset") or ""), {
        "platform": "google", "ref": ref, "link": ref, "via": view, "field_types": [str(link.get("fieldType") or "")],
        "status": status, "live": status == "ENABLED", "campaign_id": camp, "ad_group_id": "", "ad_id": "",
        "container": {"entity": "campaign", "id": camp}, "own": {"entity": "campaign", "id": camp},
        "label": f"linked to campaign {camp}"}


def _local_day(stamp: str) -> str:
    """The account day of a Google change_date_time ("2026-09-10 12:34:56.1")
    or a Meta created_time; "" when unreadable."""
    text = str(stamp or "").strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    return m.group(1) if m else ""


def google_trace(client: dict, search, assets, today: dt.date) -> dict:
    """{asset resource: [consumers]} for this client's own Google account,
    with {"state", "why"}. A foreign asset (another account's resource) is
    not read and says so."""
    why = refusal(client, "google")
    if why:
        return {"state": "unavailable", "why": why, "by_asset": {}}
    if not search:
        return {"state": "unavailable", "why": "Google Ads cannot be read from here.", "by_asset": {}}
    own = _digits((client or {}).get("gads_customer_id"))
    if not own:
        return {"state": "unavailable", "why": "Google Ads is not connected for this client.", "by_asset": {}}
    mine = sorted({a for a in assets if _ASSET.fullmatch(str(a)) and _ASSET.fullmatch(str(a)).group(1) == own})
    foreign = sorted(set(a for a in assets if a) - set(mine))
    by_asset = {a: [] for a in mine}
    if not mine:
        return {"state": "complete", "why": "", "by_asset": by_asset, "foreign": foreign}
    try:
        for view, gaql in google_queries(mine):
            for row in search(client, gaql, timeout=(4, 20)) or []:
                asset, c = _google_consumer(view, row)
                if asset in by_asset and c["ref"]:
                    by_asset[asset].append(c)
    except Exception as exc:  # noqa: BLE001 - said, never an empty answer
        return {"state": "unavailable", "why": f"Google Ads could not be read ({type(exc).__name__}).",
                "by_asset": {}}
    since, note = {}, ""
    try:
        for row in search(client, change_history_query(today), timeout=(4, 20)) or []:
            ev = row.get("changeEvent") or {}
            name, day = str(ev.get("changeResourceName") or ""), _local_day(ev.get("changeDateTime"))
            if name and day and (name not in since or day < since[name]):
                since[name] = day
    except Exception as exc:  # noqa: BLE001 - the start days are then unknown, and said
        note = f"The change history could not be read ({type(exc).__name__}), so start days are unknown."
    for asset, rows in by_asset.items():
        for c in rows:
            day = since.get(c["link"]) or ""
            c["since"] = day or None
            c["since_basis"] = "the account's change history" if day else None
    return {"state": "complete", "why": note, "by_asset": {a: dedupe(r) for a, r in by_asset.items()},
            "foreign": foreign}


# ------------------------------------------------------------------ Meta

META_FIELDS = ("id,name,adset_id,campaign_id,account_id,effective_status,created_time,"
               "creative{id,image_hash,video_id,object_story_spec,asset_feed_spec}")


def creative_media(creative: dict) -> tuple:
    """(image hashes, video ids) a Meta creative carries, wherever it keeps them."""
    c = creative or {}
    hashes, videos = set(), set()

    def add(h=None, v=None):
        if h:
            hashes.add(str(h))
        if v:
            videos.add(_digits(v))
    add(c.get("image_hash"), c.get("video_id"))
    spec = c.get("object_story_spec") or {}
    link = spec.get("link_data") or {}
    add(link.get("image_hash"))
    for child in link.get("child_attachments") or []:
        add((child or {}).get("image_hash"), (child or {}).get("video_id"))
    video = spec.get("video_data") or {}
    add(video.get("image_hash"), video.get("video_id"))
    feed = c.get("asset_feed_spec") or {}
    for img in feed.get("images") or []:
        add((img or {}).get("hash"))
    for vid in feed.get("videos") or []:
        add(None, (vid or {}).get("video_id"))
    return hashes - {""}, videos - {""}


def _meta_consumer(ad: dict, acct: str, matched: str) -> dict:
    ad_id = _digits(ad.get("id"))
    status = str(ad.get("effective_status") or "")
    adset = _digits(ad.get("adset_id"))
    return {"platform": "meta", "ref": f"act_{acct}/ads/{ad_id}", "link": f"act_{acct}/ads/{ad_id}",
            "via": "meta_creative", "field_types": [matched], "status": status, "live": status == "ACTIVE",
            "campaign_id": _digits(ad.get("campaign_id")), "ad_group_id": adset, "ad_id": ad_id,
            "container": {"entity": "adset", "id": adset}, "own": {"entity": "ad", "id": ad_id},
            "since": _local_day(ad.get("created_time")) or None,
            "since_basis": "the ad's created time" if ad.get("created_time") else None,
            "label": f"ad {ad_id} in ad set {adset}"}


def meta_trace(client: dict, graph, wanted: dict) -> dict:
    """wanted: {lineage id: {"image_hash", "video_id"}}. One read of the
    account's ads, matched here. More ads than one page holds is partial."""
    why = refusal(client, "meta")
    acct = _digits((client or {}).get("meta_ad_account_id"))
    if why:
        return {"state": "unavailable", "why": why, "by_version": {}}
    if not graph or not acct:
        return {"state": "unavailable", "why": "Meta cannot be read from here.", "by_version": {}}
    try:
        body = graph(client)("GET", f"act_{acct}/ads", {"fields": META_FIELDS, "limit": META_ADS_LIMIT}) or {}
    except Exception as exc:  # noqa: BLE001
        return {"state": "unavailable", "why": f"Meta could not be read ({type(exc).__name__}).", "by_version": {}}
    by_version = {k: [] for k in wanted}
    for ad in body.get("data") or []:
        if _digits(ad.get("account_id")) not in ("", acct):
            continue
        hashes, videos = creative_media(ad.get("creative") or {})
        for key, refs in wanted.items():
            if refs.get("image_hash") and refs["image_hash"] in hashes:
                by_version[key].append(_meta_consumer(ad, acct, "image_hash"))
            elif refs.get("video_id") and refs["video_id"] in videos:
                by_version[key].append(_meta_consumer(ad, acct, "video_id"))
    more = bool((body.get("paging") or {}).get("next"))
    return {"state": "partial" if more else "complete",
            "why": f"The account has more than {META_ADS_LIMIT} ads; only the first {META_ADS_LIMIT} were read."
            if more else "", "by_version": {k: dedupe(v) for k, v in by_version.items()}}


# ------------------------------------------------------------------ one answer per asset

def dedupe(consumers) -> list:
    """One consumer per serving resource: the same ad holding the asset in
    two places is one consumer (its field types kept)."""
    out, seen = [], {}
    for c in consumers or []:
        ref = c.get("ref")
        if not ref:
            continue
        if ref in seen:
            held = out[seen[ref]]
            held["field_types"] = sorted(set(held.get("field_types") or []) | set(c.get("field_types") or []))
            continue
        seen[ref] = len(out)
        out.append(dict(c, field_types=sorted(set(c.get("field_types") or []))))
    return out


def trace_all(client: dict, search, graph, vers, today: dt.date) -> dict:
    """{lineage id: {"state", "consumers", "why"}} for the given versions.
    A version pushed nowhere is complete with no consumers; one whose
    platform could not be read is unavailable (or partial when the other
    platform answered) and claims nothing about that platform."""
    vers = [v for v in vers or [] if isinstance(v, dict)]
    google_assets = [v["google"] for v in vers if v.get("google")]
    meta_wanted = {v["id"]: platform_refs(v)["meta"] for v in vers if "meta" in platform_refs(v)}
    g = google_trace(client, search, google_assets, today) if google_assets else None
    m = meta_trace(client, graph, meta_wanted) if meta_wanted else None
    out = {}
    for v in vers:
        states, whys, found = [], [], []
        if v.get("google"):
            if g["state"] == "complete" and v["google"] in (g.get("by_asset") or {}):
                states.append("complete")
                found += g["by_asset"][v["google"]]
                if g.get("why"):
                    whys.append(g["why"])
            elif g["state"] == "complete":
                states.append("unavailable")
                whys.append("The Google asset belongs to another account than this client's, so it was not read.")
            else:
                states.append("unavailable")
                whys.append(g.get("why") or "Google Ads could not be read.")
        if v["id"] in meta_wanted:
            states.append(m["state"])
            found += (m.get("by_version") or {}).get(v["id"]) or []
            if m.get("why"):
                whys.append(m["why"])
        if not states or all(s == "complete" for s in states):
            state = "complete"
        elif any(s in ("complete", "partial") for s in states) or found:
            state = "partial"
        else:
            state = "unavailable"
        out[v["id"]] = {"state": state, "consumers": dedupe(found), "why": " ".join(whys)[:600],
                        "pushed": bool(platform_refs(v))}
    return out


def consumers(version, client=None, search=None, graph=None, today=None) -> list:
    """The ads that use one asset version. Nothing is claimed for an asset
    that is not a library version, or when no account can be read."""
    if not isinstance(version, dict) or not version.get("id") or client is None:
        return []
    got = trace_all(client, search, graph, [version], today or dt.date.today()).get(version["id"]) or {}
    return list(got.get("consumers") or []) if got.get("state") in ("complete", "partial") else []


# ------------------------------------------------------------------ results, owned only

def _range(start, end) -> str:
    return f"segments.date BETWEEN '{start}' AND '{end}'"


def _num(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _zero(currency=None) -> dict:
    return {"spend": 0.0, "impressions": 0.0, "clicks": 0.0, "conversions": 0.0, "link_clicks": None,
            "currency": currency}


def _google_row_totals(row: dict, currency) -> dict:
    m = row.get("metrics") or {}
    cost = _num(m.get("costMicros"))
    return {"spend": (cost / 1e6) if cost is not None else None, "impressions": _num(m.get("impressions")),
            "clicks": _num(m.get("clicks")), "conversions": _num(m.get("conversions")), "link_clicks": None,
            "currency": currency}


def _add(a: dict, b: dict) -> dict:
    out = dict(a)
    for k in ("spend", "impressions", "clicks", "conversions", "link_clicks"):
        x, y = a.get(k), b.get(k)
        out[k] = None if x is None or y is None else x + y
    return out


def account_currency(client: dict, platform: str, search=None, graph=None):
    """The account's own currency: the client row's, else one read of the
    account; None (said as not read) when neither answers."""
    c = client or {}
    held = c.get("gads_currency") if platform == "google" else c.get("meta_currency")
    if held:
        return str(held)
    try:
        if platform == "google" and search:
            rows = search(c, "SELECT customer.currency_code FROM customer LIMIT 1", timeout=(4, 20)) or []
            return str(((rows[0] if rows else {}).get("customer") or {}).get("currencyCode") or "") or None
        acct = _digits(c.get("meta_ad_account_id"))
        if platform == "meta" and graph and acct:
            return str((graph(c)("GET", f"act_{acct}", {"fields": "currency"}) or {}).get("currency") or "") or None
    except Exception:  # noqa: BLE001 - the currency is then not read, and said
        return None
    return None


def google_totals(search, client: dict, entity: str, keys, start, end) -> dict:
    """{key: totals} for Google entities over [start, end] (account days).
    entity: ad_group_ad | asset_group (by resource name), ad_group | campaign
    (by id). An entity the read did not return had no delivery in the window
    (the read answered); a failed read raises Unreadable."""
    keys = sorted({str(k) for k in keys or [] if k})
    if not keys:
        return {}
    why = refusal(client, "google")
    if why:
        raise Unreadable(why)
    currency = account_currency(client, "google", search=search)
    if entity in ("ad_group_ad", "asset_group"):
        field = f"{entity}.resource_name"
        keys = [k for k in keys if re.fullmatch(r"customers/[0-9]+/[A-Za-z]+/[0-9~]+", k)]
        where = f"{field} IN ({_quoted(keys)})"
    elif entity in ("ad_group", "campaign"):
        field = f"{entity}.id"
        keys = [k for k in keys if k.isdigit()]
        where = f"{field} IN ({', '.join(keys)})"
    else:
        raise Unreadable(f"Unknown entity {entity}.")
    if not keys:
        return {}
    gaql = (f"SELECT {field}, metrics.cost_micros, metrics.conversions, metrics.impressions, metrics.clicks "
            f"FROM {entity} WHERE {where} AND {_range(start, end)}")
    try:
        rows = search(client, gaql, timeout=(4, 20)) or []
    except Exception as exc:  # noqa: BLE001
        raise Unreadable(f"Google Ads could not be read ({type(exc).__name__}).") from None
    out = {k: _zero(currency) for k in keys}
    camel = {"ad_group_ad": "adGroupAd", "asset_group": "assetGroup", "ad_group": "adGroup", "campaign": "campaign"}
    for row in rows:
        obj = row.get(camel[entity]) or {}
        key = str(obj.get("resourceName") if entity in ("ad_group_ad", "asset_group") else obj.get("id") or "")
        if key in out:
            out[key] = _add(out[key], _google_row_totals(row, currency))
    return out


def _meta_row_totals(row: dict, currency) -> dict:
    return {"spend": _num(row.get("spend")), "impressions": _num(row.get("impressions")),
            "clicks": _num(row.get("clicks")), "conversions": None, "link_clicks": _num(row.get("inline_link_clicks")),
            "currency": currency}


def meta_totals(graph, client: dict, level: str, ids, start, end) -> dict:
    """{id: totals} for Meta ads (level "ad", one account read) or one ad
    set or ad at a time (level "node"), over [start, end]. No delivery in the
    window is zero; a failed read raises Unreadable."""
    ids = sorted({_digits(i) for i in ids or [] if _digits(i)})
    if not ids:
        return {}
    why = refusal(client, "meta")
    if why:
        raise Unreadable(why)
    acct = _digits((client or {}).get("meta_ad_account_id"))
    if not graph or not acct:
        raise Unreadable("Meta cannot be read from here.")
    currency = account_currency(client, "meta", graph=graph)
    call = graph(client)
    span = {"since": str(start), "until": str(end)}
    fields = "ad_id,spend,impressions,clicks,inline_link_clicks"
    out = {i: dict(_zero(currency), conversions=None, link_clicks=0.0) for i in ids}
    try:
        if level == "ad":
            body = call("GET", f"act_{acct}/insights", {
                "level": "ad", "fields": fields, "time_range": span, "limit": META_ADS_LIMIT,
                "filtering": [{"field": "ad.id", "operator": "IN", "value": ids}]}) or {}
            if (body.get("paging") or {}).get("next"):
                raise Unreadable("More ads than one page holds; the rest were not read.")
            for row in body.get("data") or []:
                key = _digits(row.get("ad_id"))
                if key in out:
                    out[key] = _meta_row_totals(row, currency)
        else:
            for i in ids:
                body = call("GET", f"{i}/insights", {"fields": "spend,impressions,clicks,inline_link_clicks",
                                                     "time_range": span}) or {}
                rows = body.get("data") or []
                if rows:
                    out[i] = _meta_row_totals(rows[0], currency)
    except Unreadable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise Unreadable(f"Meta could not be read ({type(exc).__name__}).") from None
    return out


def own_results(client: dict, search, graph, found, start, end) -> dict:
    """{consumer ref: totals or {"state": "unavailable", "why"}}: each
    consumer's own result over the window, read live, owned numbers only."""
    out = {}
    groups = {}
    for c in found or []:
        own = c.get("own") or {}
        groups.setdefault((c.get("platform"), own.get("entity")), []).append(c)
    for (platform, entity), items in groups.items():
        try:
            if platform == "google":
                keys = [(c.get("own") or {}).get("ref") or (c.get("own") or {}).get("id") for c in items]
                got = google_totals(search, client, entity, keys, start, end)
                for c, k in zip(items, keys):
                    out[c["ref"]] = got.get(str(k)) or {"state": "unavailable", "why": "Not returned."}
            else:
                keys = [(c.get("own") or {}).get("id") for c in items]
                got = meta_totals(graph, client, "ad", keys, start, end)
                for c, k in zip(items, keys):
                    out[c["ref"]] = got.get(_digits(k)) or {"state": "unavailable", "why": "Not returned."}
        except Unreadable as exc:
            for c in items:
                out[c["ref"]] = {"state": "unavailable", "why": str(exc)[:200]}
    return out


def nested(found) -> list:
    """Pairs of consumers where one sits inside the other: a campaign level
    link (or asset group) and anything in that campaign, or an ad group link
    and an ad in that ad group. Their spend overlaps."""
    pairs = []
    items = list(found or [])
    for a in items:
        for b in items:
            if a is b or a.get("platform") != b.get("platform") or a.get("platform") != "google":
                continue
            outer = a.get("own", {}).get("entity")
            if outer == "campaign" and a.get("campaign_id") and a.get("campaign_id") == b.get("campaign_id"):
                pairs.append((a["ref"], b["ref"]))
            elif outer == "ad_group" and b.get("own", {}).get("entity") == "ad_group_ad" \
                    and a.get("ad_group_id") and a.get("ad_group_id") == b.get("ad_group_id"):
                pairs.append((a["ref"], b["ref"]))
    return pairs


def rollup(found, results: dict | None = None) -> dict:
    """An asset's consumers, counted once each by resource name, with totals
    per currency. No consumers: no result at all (None, never zero). A total
    is withheld when a result could not be read, or when one consumer sits
    inside another (the same spend twice)."""
    items = dedupe(found)
    if not items:
        return {"used": False, "ads": 0, "by_currency": {}, "totals": None, "why": UNUSED}
    results = results or {}
    out = {"used": True, "ads": len(items), "refs": [c["ref"] for c in items],
           "platforms": sorted({c.get("platform") for c in items}), "by_currency": {}, "totals": None, "why": ""}
    overlap = nested(items)
    if overlap:
        out["why"] = ("One consumer sits inside another (a link at the campaign or ad group and an ad in it), so a "
                      "total would count the same spend twice; each is shown on its own.")
        return out
    if not results:
        out["why"] = "Results were not read."
        return out
    sums = {}
    for c in items:
        r = results.get(c["ref"])
        if not r or r.get("state") == "unavailable":
            out["why"] = "A consumer's result could not be read, so no total is shown."
            return dict(out, by_currency={})
        cur = r.get("currency") or "unknown currency"
        held = sums.get(cur) or {"spend": 0.0, "impressions": 0.0, "clicks": 0.0, "conversions": 0.0,
                                 "link_clicks": 0.0}
        for k in held:
            v = r.get(k)
            held[k] = None if v is None or held[k] is None else held[k] + v
        sums[cur] = held
    out["by_currency"] = sums
    if len(sums) == 1:
        out["totals"] = dict(next(iter(sums.values())), currency=next(iter(sums)))
    else:
        out["why"] = "The consumers spend in more than one currency; each currency is totalled on its own."
    return out


def change_key(lineage: str, ref: str) -> str:
    return hashlib.sha256(f"{lineage}|{ref}".encode()).hexdigest()[:20]
