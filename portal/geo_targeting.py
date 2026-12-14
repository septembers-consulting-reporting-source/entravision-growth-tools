"""Location targeting, one implementation for every campaign type.

Round 38 (Jefe: "geo targeting needs to be this for all campaign types",
pointing at docs/targeting/location-targeting).

Both builders had a single location dropdown that hardcoded
`geoTargetTypeSetting: {positiveGeoTargetType: PRESENCE}`. The location
targeting doc is a good deal more than that, and it is the same for every
campaign type, so it lives here once:

* many positive locations, not one;
* excluded (negative) locations;
* proximity radii around a point;
* the presence choice: PRESENCE (people in or regularly in the area) vs
  PRESENCE_OR_INTEREST (also people who searched for or showed interest
  in it). Negative geo targeting only supports PRESENCE, which the doc is
  explicit about, so an exclusion is always by presence.

The functions are pure. `build(spec, *, rn, resolve, require)` takes:
  spec     the plan's location block (see SHAPE below);
  rn       f(kind, temp_id) -> a temporary resource name, the caller's;
  resolve  f(location_id) -> the geo target constant resource name, which
           is where the caller checks the id against the account catalog
           so a browser cannot name a geo constant the account never saw;
  require  the caller's assertion (PlanError, SearchError, ...), so the
           refusal reads in the caller's own voice.
and returns (type_setting, criteria_ops): the fragment to merge into the
campaign, and the list of campaignCriterion create operations.

SHAPE of the location block, all keys optional:
  {"geoTargetType": "PRESENCE" | "PRESENCE_OR_INTEREST",
   "locations": ["2840", ...],           # positive geo target constant ids
   "excludedLocations": ["1014044", ...], # negative geo target constant ids
   "proximities": [{"radius": 10, "unit": "MILES",
                    "lat": 34.0522, "lon": -118.2437, "label": "HQ"}]}

Back-compatibility: a lone "locationId" is read as locations=[locationId].
"""

POSITIVE_GEO_TYPES = ("PRESENCE", "PRESENCE_OR_INTEREST")
RADIUS_UNITS = ("MILES", "KILOMETERS")
MAX_LOCATIONS = 250            # our request budget, not a Google limit
MAX_EXCLUDED = 250
MAX_PROXIMITIES = 20
MILE_MAX, KM_MAX = 500, 800    # Google's proximity radius caps


def resolve_geo_id(loc_id, *, catalog_items, require):
    """The geo target constant resource name for a location the operator
    chose.

    Round 41: a geo target constant is global, not account scoped, and the
    ids the picker offers come from Google's own SuggestGeoTargetConstants
    read on the server. So a numeric id resolves directly to its resource
    name; a catalog hit (a preset, or the pre-read states) is preferred
    when present so the canonical resource name is used verbatim. Anything
    that is neither is refused, so a hand-edited draft cannot smuggle in a
    non-id."""
    s = str(loc_id).strip()
    # A value that is already a full geo target constant resource name (the
    # Search builder's catalog stores ids that way) passes through.
    if s.startswith("geoTargetConstants/") and s[len("geoTargetConstants/"):].isdigit():
        return s
    for item in catalog_items or ():
        if str(item.get("id")) == s and item.get("resourceName"):
            return item["resourceName"]
    require(s.isdigit(), f"Unknown location id {s!r}. Search and choose it again.")
    return f"geoTargetConstants/{s}"


def positive_locations(spec) -> list:
    """The positive location ids a spec asks for, lone locationId included."""
    spec = spec or {}
    locations = spec.get("locations") or []
    if not isinstance(locations, list):
        locations = []
    ids = [str(x) for x in locations if str(x).strip()]
    lone = str(spec.get("locationId") or "").strip()
    if lone and lone not in ids:
        ids.insert(0, lone)
    return ids


def _micro(value):
    return int(round(float(value) * 1_000_000))


def build(spec, *, rn, resolve, require, campaign_temp=-2):
    """Return (type_setting, criteria_ops) for one campaign's locations.

    A campaign with no positive location and no proximity defaults to all
    regions, which the doc states and which is a real choice, so it is
    allowed and simply produces no positive criteria."""
    spec = spec or {}
    campaign_rn = rn("campaigns", campaign_temp)

    positive_type = spec.get("geoTargetType", "PRESENCE")
    require(positive_type in POSITIVE_GEO_TYPES,
            "Location targeting must be PRESENCE or PRESENCE_OR_INTEREST.")

    require(isinstance(spec.get("locations") or [], list) and isinstance(spec.get("excludedLocations") or [], list),
            "Locations must be a list.")
    pos_ids = positive_locations(spec)
    require(len(pos_ids) <= MAX_LOCATIONS,
            f"At most {MAX_LOCATIONS} targeted locations in one campaign.")
    excluded = [str(x) for x in (spec.get("excludedLocations") or []) if str(x).strip()]
    require(len(excluded) <= MAX_EXCLUDED,
            f"At most {MAX_EXCLUDED} excluded locations in one campaign.")
    # Round 779 (audit portal27-1): one place can be spelled three ways
    # ("2840", " 2840", "geoTargetConstants/2840"), and the Search catalog
    # and the picker use different ones. Resolve first, then look for
    # duplicates and overlap on the resource names Google will receive.
    positive = [resolve(i) for i in pos_ids]
    negative = [resolve(i) for i in excluded]
    require(len(set(positive)) == len(positive),
            "Remove duplicate targeted locations.")
    require(len(set(negative)) == len(negative),
            "Remove duplicate excluded locations.")
    overlap = set(positive) & set(negative)
    require(not overlap,
            "A location cannot be both targeted and excluded: "
            + ", ".join(sorted(str(o).rsplit("/", 1)[-1] for o in overlap)))

    proximities = spec.get("proximities") or []
    require(isinstance(proximities, list) and len(proximities) <= MAX_PROXIMITIES,
            f"At most {MAX_PROXIMITIES} proximity targets.")

    # The type setting. Negative geo targeting supports only PRESENCE, so an
    # exclusion is always by presence and the field is set only when there
    # is something to exclude, so we never claim an exclusion mode on a
    # campaign that excludes nothing.
    type_setting = {"positiveGeoTargetType": positive_type}
    if excluded:
        type_setting["negativeGeoTargetType"] = "PRESENCE"

    ops = []
    for resource in positive:
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": campaign_rn,
            "location": {"geoTargetConstant": resource}}}})
    for resource in negative:
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": campaign_rn,
            "negative": True,
            "location": {"geoTargetConstant": resource}}}})
    for prox in proximities:
        require(isinstance(prox, dict), "Each proximity target is an object.")
        unit = prox.get("unit", "MILES")
        require(unit in RADIUS_UNITS, "Proximity radius unit is MILES or KILOMETERS.")
        try:
            radius = float(prox.get("radius"))
        except (TypeError, ValueError):
            require(False, "Proximity needs a numeric radius.")
        cap = MILE_MAX if unit == "MILES" else KM_MAX
        # Round 779 (audit portal27-6): the sentence says what the check
        # accepts (above 0, as the estimator's preflight does), not "1 to".
        require(0 < radius <= cap, f"Proximity radius must be above 0 and at most {cap} {unit.lower()}.")
        proximity = {"radius": radius, "radiusUnits": unit}
        place = str(prox.get("place") or "").strip()
        if place:
            # Round 43 (Jefe): a radius is entered as a zip or city, not
            # coordinates. Google's ProximityInfo takes an address and
            # geocodes it server-side, so a zip becomes a postal code and
            # anything else a city; validateOnly is where Google resolves it.
            country = (str(prox.get("countryCode") or "US").strip().upper() or "US")[:2]
            address = {"countryCode": country}
            if place.replace("-", "").replace(" ", "").isdigit():
                address["postalCode"] = place
            else:
                address["cityName"] = place
            proximity["address"] = address
        else:
            try:
                lat, lon = float(prox.get("lat")), float(prox.get("lon"))
            except (TypeError, ValueError):
                require(False, "A radius needs a zip code or city.")
            require(-90 <= lat <= 90 and -180 <= lon <= 180,
                    "Proximity latitude or longitude is out of range.")
            proximity["geoPoint"] = {"latitudeInMicroDegrees": _micro(lat),
                                     "longitudeInMicroDegrees": _micro(lon)}
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": campaign_rn, "proximity": proximity}}})
    return type_setting, ops
