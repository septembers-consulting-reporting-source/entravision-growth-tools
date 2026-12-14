"""Live location suggestions for the campaign builders.

Round 41. Google's own location picker suggests any place as you type and
shows its reach; ours read a small fixed catalog (the country and its
states). This closes that gap with Google's own service,
GeoTargetConstantService.SuggestGeoTargetConstants, so "Enter another
location" suggests the same places Google Ads does, with the same reach,
because the reach comes straight from Google.

Two facts from the location-targeting docs, read for this round:

* The suggest response carries a reach estimate per suggestion. That
  number is Google's, so it is shown as read. When Google returns no
  reach for a suggestion (some granular targets), the picker says so
  rather than inventing one.
* The Google Ads API exposes no boundary geometry for a location, so the
  highlighted map areas in Google's own UI cannot be drawn from any data
  this product can read. The picker does not fake them.

The service is global, not account scoped: a geo target constant is the
same resource for every account, so this reads it with the client's
credentials but calls the constant service directly. Pure over an
injected `post`, like the catalog reader.
"""

GADS_BASE = "https://googleads.googleapis.com"
SUGGEST_MAX = 25          # our request budget for one keystroke's results
MIN_QUERY = 2             # Google rejects a one character location query


class GeoSearchError(RuntimeError):
    pass


def _reach(value):
    """Google's reach as an int, or None when it did not report one.

    None is not zero: 'Google did not estimate a reach for this place' and
    'this place reaches nobody' are different facts, and the picker shows
    them differently."""
    if value in (None, "", "0", 0):
        # A zero reach from Google is a real answer; keep it. Only a
        # missing field is None.
        return 0 if value in ("0", 0) else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize(results) -> list:
    """Shape SuggestGeoTargetConstants results into what the picker reads."""
    out = []
    for row in results or ():
        gtc = row.get("geoTargetConstant") or {}
        if not gtc.get("id"):
            continue
        parents = [p.get("name") for p in (row.get("geoTargetConstantParents") or [])
                   if p.get("name")]
        out.append({
            "id": str(gtc.get("id")),
            "resourceName": gtc.get("resourceName") or f"geoTargetConstants/{gtc.get('id')}",
            "name": gtc.get("name") or str(gtc.get("id")),
            "canonicalName": gtc.get("canonicalName") or gtc.get("name") or "",
            "targetType": gtc.get("targetType") or "",
            "countryCode": gtc.get("countryCode") or "",
            "status": gtc.get("status") or "",
            "parents": parents,
            "reach": _reach(row.get("reach")),
        })
    return out


def suggest(post, query, *, locale="en", country_code="", api_version,
            limit=SUGGEST_MAX) -> list:
    """Suggestions for a typed location query, or a named refusal.

    `post(url, json=...)` carries the client's authenticated headers, the
    same injected caller the catalog reader uses. Only ENABLED constants
    are returned; a place Google is retiring is not offered as new
    targeting."""
    q = str(query or "").strip()
    if len(q) < MIN_QUERY:
        raise GeoSearchError(f"Type at least {MIN_QUERY} characters to search.")
    body = {"locale": locale or "en",
            "locationNames": {"names": [q]}}
    if country_code:
        body["countryCode"] = country_code
    url = f"{GADS_BASE}/{api_version}/geoTargetConstants:suggest"
    try:
        resp = post(url, json=body)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001 - the cause is what the caller shows
        raise GeoSearchError(_cause(exc)) from None
    rows = normalize(data.get("geoTargetConstantSuggestions") or [])
    live = [r for r in rows if r["status"] in ("", "ENABLED")]
    # Google returns broad-then-narrow; keep that order, cap to our budget.
    return live[:limit]


def _cause(exc) -> str:
    import json as _json
    raw = str(exc)
    try:
        # Audit portal27-2: Google's reason is in the response body.
        msg = (getattr(exc, "response", None).json().get("error") or {}).get("message")
        if msg and isinstance(msg, str):
            return msg
    except Exception:  # noqa: BLE001
        pass
    raw = raw.split(" for url:")[0]
    try:
        body = _json.loads(raw)
        msg = (body.get("error") or {}).get("message")
        if msg:
            return str(msg)
    except Exception:  # noqa: BLE001
        pass
    return raw[:300] or "The location search could not be completed."
