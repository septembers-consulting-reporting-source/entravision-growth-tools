"""Bounded Google Ads catalog reads over the existing authenticated session.

Round 33. Adapted from the september-pmax-builder-v2 candidate, with four
corrections found in review. `post(url, json=..., timeout=...)` is injected
with auth headers already bound, so nothing here stores a token, selects an
account, or adds an SDK dependency.

The rule the whole module exists to enforce: an exception is UNAVAILABLE,
never a successful empty catalog. A picker that shows nothing because the
read failed, and a picker that shows nothing because the account genuinely
holds nothing, are different facts and must never render the same.

## What was corrected against the candidate

* **A bodiless 200 was being normalised into a confirmed empty catalog.**
  The candidate accepted any dict without an `error` key and then read
  `data.get('results', [])`, so a truncated body, a proxy error page or a
  wrong endpoint all became `{'state': 'complete', 'items': []}`. Google
  omits repeated fields when a page has no rows, which is true, but that
  is only a reason to accept a missing `results` ALONGSIDE evidence that
  a real search response arrived. `fieldMask` is that evidence: the API
  returns it on every successful search, empty or not. Without one of the
  two keys this now raises.
* **A query with no LIMIT and no filter could brick the picker.** The
  candidate raised, correctly, on exceeding the row budget, and then told
  the operator to add a filter it gave them no way to pass. `where=`
  accepts a server built clause so a large account is narrowable instead
  of permanently unusable.
* **Every failure said the same sentence.** A permission denial, an
  expired token, a bad developer token and a DNS failure are four
  different problems with four different remedies. The status and the
  API's own error message now reach the message, with no token echoed.
* `apply_goal_evidence` refuses an empty standard goal catalog, because
  the exact goal claim downstream is built on that coverage.
"""
import json as _json

MAX_ROWS = 2000
MAX_PAGES = 10


class CatalogUnavailable(RuntimeError):
    """A catalog could not be established. Never an empty catalog."""


QUERIES = {
    'assets': ("SELECT asset.resource_name, asset.id, asset.name, asset.type, "
               "asset.image_asset.full_size.width_pixels, "
               "asset.image_asset.full_size.height_pixels, "
               "asset.image_asset.full_size.url, "
               "asset.youtube_video_asset.youtube_video_id FROM asset "
               "WHERE asset.type IN ('IMAGE','YOUTUBE_VIDEO')"),
    # Round 46. The account's saved TEXT assets, so a builder field (a
    # business name, a headline, a description) can reuse an approved line
    # instead of retyping it. A text asset carries no role of its own in
    # Google's model -- the same line can serve as a headline in one
    # campaign and a business name in another -- so the pool is read whole
    # and the field decides what fits by length, client side. Only assets
    # that actually carry text are offered.
    'textAssets': ("SELECT asset.resource_name, asset.id, asset.name, "
                   "asset.type, asset.text_asset.text FROM asset "
                   "WHERE asset.type = 'TEXT'"),
    'audiences': ("SELECT audience.resource_name, audience.id, audience.name, "
                  "audience.scope FROM audience WHERE audience.status = 'ENABLED'"),
    # 2026-09-14: this returned HTTP 400 on every account. product_link
    # carries the link itself and its type, and no status: a link's state
    # lives on product_link_invitation, which is a different resource. So
    # the id and the link id are read here and the state is absent rather
    # than wrong. An absent state must not read as a denied one, which is
    # why the picker only blocks a merchant Google actually called blocked.
    'merchants': ("SELECT product_link.merchant_center.merchant_center_id, "
                  "product_link.product_link_id, product_link.type "
                  "FROM product_link WHERE product_link.type = 'MERCHANT_CENTER'"),
    'conversionActions': (
        "SELECT conversion_action.resource_name, conversion_action.id, "
        "conversion_action.name, conversion_action.status, "
        "conversion_action.category, conversion_action.origin, "
        "conversion_action.primary_for_goal, "
        "conversion_action.value_settings.default_value "
        "FROM conversion_action WHERE conversion_action.status = 'ENABLED'"),
    'standardGoals': ("SELECT customer_conversion_goal.category, "
                      "customer_conversion_goal.origin, "
                      "customer_conversion_goal.biddable "
                      "FROM customer_conversion_goal"),
    # Round 37. Locations and languages were borrowed from the Search
    # studio's context, which shapes them as {id, label} and carries no
    # resourceName. The builder reads {id, name, resourceName}, so every
    # option rendered with a blank label and the compiler would have
    # raised KeyError on resourceName the moment anybody validated. They
    # are catalogs here now, under the same rule as the rest: a failed
    # read is unavailable with its cause, never an empty picker.
    'locations': ("SELECT geo_target_constant.resource_name, "
                  "geo_target_constant.id, geo_target_constant.name, "
                  "geo_target_constant.target_type, "
                  "geo_target_constant.country_code "
                  "FROM geo_target_constant "
                  "WHERE geo_target_constant.status = 'ENABLED' "
                  "AND geo_target_constant.country_code = 'US' "
                  "AND geo_target_constant.target_type IN ('Country', 'State')"),
    'languages': ("SELECT language_constant.resource_name, "
                  "language_constant.id, language_constant.name, "
                  "language_constant.code FROM language_constant "
                  "WHERE language_constant.targetable = TRUE"),
    # A UserList is not an Audience. Google's remarketing docs are explicit:
    # Audience is the primitive Performance Max targets (through an asset
    # group signal) and UserList is the one Search, Display and Video
    # target directly. A customer match list is a UserList, so it cannot
    # be a PMax signal until it is wrapped in an Audience. The builder
    # reads both and says which is which rather than showing an empty
    # audience picker to an account full of lists.
    'userLists': ("SELECT user_list.resource_name, user_list.id, "
                  "user_list.name, user_list.type, "
                  "user_list.membership_status, user_list.read_only, "
                  "user_list.size_for_display, user_list.size_for_search, "
                  "user_list.eligible_for_display, "
                  "user_list.eligible_for_search "
                  "FROM user_list WHERE user_list.membership_status = 'OPEN'"),
}

# Clauses a caller may append. An allowlist rather than free text, because
# a filter assembled from anything a browser sent is a GAQL injection with
# extra steps.
FILTERS = {
    'assets': {
        'images': "asset.type = 'IMAGE'",
        'videos': "asset.type = 'YOUTUBE_VIDEO'",
    },
    'audiences': {
        'customer': "audience.scope = 'CUSTOMER'",
    },
    'userLists': {
        'crm': "user_list.type = 'CRM_BASED'",
        'rule': "user_list.type = 'RULE_BASED'",
    },
}


def _cause(exc) -> str:
    """What actually went wrong, in a sentence, with no token in it.

    A response object carries the two things worth knowing: the status,
    and whatever Google said in its error envelope. Anything else is a
    transport failure and says so by its type."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    detail = ""
    try:
        body = resp.json() if resp is not None else None
        err = (body or {}).get("error") or {}
        # 2026-09-14: the Merchant Center read failed for weeks as "HTTP 400:
        # Request contains an invalid argument", which is the envelope and
        # says nothing. Google puts the actual cause one level down, in
        # details[].errors[].message, and it names the field it refused.
        # Taking the envelope and stopping there is how a precise refusal
        # becomes an unactionable one.
        inner = ""
        for entry in err.get("details") or []:
            for item in (entry or {}).get("errors") or []:
                text = str((item or {}).get("message") or "").strip()
                if text:
                    inner = text
                    break
            if inner:
                break
        detail = (inner or str(err.get("message") or err.get("status") or ""))[:300]
    except Exception:  # noqa: BLE001 - a body we cannot parse is not a cause
        detail = ""
    if status and detail:
        return f"HTTP {status}: {detail}"
    if status:
        return f"HTTP {status}"
    return type(exc).__name__


def read_catalog(post, base_url, name, *, where=None, max_rows=MAX_ROWS,
                 max_pages=MAX_PAGES):
    """One named catalog, whole, or an exception saying why not.

    Never returns a partial list. Exceeding either budget raises, because
    a truncated asset library that looks complete is how somebody picks
    the wrong image and never finds out."""
    if name not in QUERIES:
        raise CatalogUnavailable('Unknown catalog.')
    query = QUERIES[name]
    if where:
        clause = (FILTERS.get(name) or {}).get(where)
        if not clause:
            raise CatalogUnavailable(f'{name} has no filter named {where!r}.')
        query += f" AND {clause}" if " WHERE " in query else f" WHERE {clause}"
    out = read_query(post, base_url, name, query, max_rows=max_rows, max_pages=max_pages)
    out['filter'] = where or ''
    return out


def read_query(post, base_url, name, query, *, max_rows=MAX_ROWS,
               max_pages=MAX_PAGES):
    """Any GAQL query, whole, under the same rules as a catalog: a
    search envelope or an exception, never a partial list, never an empty
    list standing in for a failure. Round 36 lifted this out of
    read_catalog so the Performance Max reporting reads (asset groups,
    assets, placements, products, criteria) share one reader and one
    honesty rule instead of five copies of the loop."""
    rows, token, seen = [], None, set()
    for _page in range(max_pages):
        body = {'query': query}
        if token:
            body['pageToken'] = token
        try:
            response = post(base_url + '/googleAds:search', json=body,
                            timeout=(4, 20))
            response.raise_for_status()
            data = response.json()
        except Exception as e:  # noqa: BLE001 - the cause belongs on the screen
            raise CatalogUnavailable(
                f'{name} could not be read. {_cause(e)}') from e
        if not isinstance(data, dict) or 'error' in data:
            raise CatalogUnavailable(f'{name} returned an invalid response.')
        # A SEARCH RESPONSE, or nothing. Google omits `results` when a page
        # has no rows, but it returns `fieldMask` on every successful
        # search, so one of the two must be present before an absent
        # `results` may be read as a genuine zero. Without this a 200 that
        # is not a search response at all becomes a confirmed empty
        # catalog, and downstream that becomes "this account owns no
        # conversion goals", which is a different and much worse claim.
        if 'results' not in data and 'fieldMask' not in data:
            raise CatalogUnavailable(
                f'{name} returned no search envelope, so an empty result '
                f'cannot be distinguished from a failed read.')
        page = data.get('results', [])
        if not isinstance(page, list) or any(not isinstance(x, dict) for x in page):
            raise CatalogUnavailable(f'{name} returned malformed rows.')
        rows.extend(page)
        if len(rows) > max_rows:
            raise CatalogUnavailable(
                f'{name} exceeds the {max_rows} row budget. Narrow it with a '
                f'filter; no partial catalog was returned.')
        token = data.get('nextPageToken')
        if not token:
            return {'state': 'complete', 'items': rows}
        if not isinstance(token, str) or token in seen:
            raise CatalogUnavailable(f'{name} returned invalid pagination.')
        seen.add(token)
    raise CatalogUnavailable(
        f'{name} exceeds the {max_pages} page budget. No partial catalog was '
        f'returned.')


def _normalize(name, result, *, client_slug, customer_id):
    if result.get('state') != 'complete':
        raise CatalogUnavailable(f'{name} is not complete.')
    items = []
    for row in result['items']:
        if name == 'assets':
            a = row['asset']
            image = a.get('imageAsset', {}).get('fullSize', {})
            items.append({
                'id': str(a['id']), 'resourceName': a['resourceName'],
                'name': a.get('name') or a['id'], 'type': a['type'],
                # Dimensions come from Google or they are absent. A missing
                # width is never a zero, and the compiler refuses an image
                # whose size it cannot read rather than guessing at it.
                'width': int(image['widthPixels']) if 'widthPixels' in image else None,
                'height': int(image['heightPixels']) if 'heightPixels' in image else None,
                'url': image.get('url'),
                'youtubeId': a.get('youtubeVideoAsset', {}).get('youtubeVideoId'),
                'clientSlug': client_slug, 'customerId': customer_id})
        elif name == 'textAssets':
            a = row['asset']
            text = (a.get('textAsset') or {}).get('text')
            # A TEXT asset with no text is not reusable copy; it is skipped
            # rather than offered as a blank option.
            if not text:
                continue
            items.append({'id': str(a['id']), 'resourceName': a['resourceName'],
                          'text': text, 'name': a.get('name') or text,
                          'clientSlug': client_slug, 'customerId': customer_id})
        elif name == 'audiences':
            a = row['audience']
            items.append({'id': str(a['id']), 'resourceName': a['resourceName'],
                          'name': a.get('name') or a['id'],
                          'scope': a.get('scope')})
        elif name == 'merchants':
            a = row['productLink']
            # The link's STATE rides along, because an id proves only that
            # a row exists. Pending, denied and linked are three different
            # answers and a retail campaign built on a pending link serves
            # nothing.
            items.append({'id': str(a['merchantCenter']['merchantCenterId']),
                          'linkId': str(a.get('productLinkId') or ''),
                          'status': a.get('status') or 'UNKNOWN'})
        elif name == 'conversionActions':
            a = row['conversionAction']
            items.append({
                'id': str(a['id']), 'resourceName': a['resourceName'],
                'name': a.get('name') or a['id'],
                'enabled': a['status'] == 'ENABLED', 'category': a['category'],
                'origin': a['origin'],
                'primaryForGoal': a.get('primaryForGoal', False),
                'defaultValue': a.get('valueSettings', {}).get('defaultValue'),
                # None, never False. A default value is not evidence that
                # a dynamic value is being sent, and the host supplies the
                # verified set separately or nobody bids on value.
                'valueVerified': None})
        elif name == 'locations':
            a = row['geoTargetConstant']
            items.append({'id': str(a['id']), 'resourceName': a['resourceName'],
                          'name': a.get('name') or str(a['id']),
                          'targetType': a.get('targetType') or '',
                          'countryCode': a.get('countryCode') or ''})
        elif name == 'languages':
            a = row['languageConstant']
            items.append({'id': str(a['id']), 'resourceName': a['resourceName'],
                          'name': a.get('name') or str(a['id']),
                          'code': a.get('code') or ''})
        elif name == 'userLists':
            a = row['userList']
            # Size and eligibility are Google's own output only fields.
            # Absent means Google did not report it, which is not zero and
            # not ineligible; the picker says so rather than deciding.
            def _size(key):
                return int(a[key]) if key in a else None
            items.append({
                'id': str(a['id']), 'resourceName': a['resourceName'],
                'name': a.get('name') or str(a['id']),
                'type': a.get('type') or 'UNKNOWN',
                'readOnly': bool(a.get('readOnly')),
                'sizeForSearch': _size('sizeForSearch'),
                'sizeForDisplay': _size('sizeForDisplay'),
                'eligibleForSearch': a.get('eligibleForSearch'),
                'eligibleForDisplay': a.get('eligibleForDisplay')})
        elif name == 'standardGoals':
            a = row['customerConversionGoal']
            items.append({'category': a['category'], 'origin': a['origin'],
                          'biddable': a.get('biddable', False)})
    return {'state': 'complete', 'items': items,
            'filter': result.get('filter') or ''}


def normalize(name, result, *, client_slug, customer_id):
    try:
        return _normalize(name, result, client_slug=client_slug,
                          customer_id=customer_id)
    except (KeyError, TypeError, ValueError) as e:
        raise CatalogUnavailable(
            f'{name} returned incomplete metadata. Refresh the account '
            f'connection.') from e


def apply_goal_evidence(actions, standard_goals, verified_value_ids,
                        recorded_value_ids=()):
    """Join complete server catalogs; value evidence is supplied by the host.

    `verified_value_ids` must originate in reviewed tracking evidence,
    never in the incoming campaign form and never in a positive default
    conversion value. A default value says what Google will use when no
    value arrives; it says nothing about whether one does.

    An EMPTY standard goal catalog is refused rather than joined. Every
    account that tracks conversions has standard goals, so zero of them
    means the read did not establish coverage, and the exact goal claim
    the compiler makes downstream rests entirely on that coverage."""
    if actions.get('state') != 'complete' or standard_goals.get('state') != 'complete':
        raise CatalogUnavailable('Conversion goal coverage is unavailable.')
    if not standard_goals['items']:
        raise CatalogUnavailable(
            'No standard conversion goals were returned, so the account goal '
            'coverage needed to pin an exact goal set is not established.')
    biddable = {(g['category'], g['origin'])
                for g in standard_goals['items'] if g.get('biddable') is True}
    return {'state': 'complete', 'items': [
        {**a,
         'accountPrimary': a.get('primaryForGoal') is True
         and (a['category'], a['origin']) in biddable,
         # Two different sentences, and the row says which one applies.
         # Reviewed means a person checked the tag and the values are
         # correct. Recorded means Google has been paid against this action
         # in the last thirty days, which is weaker evidence of correctness
         # and stronger evidence that values exist at all. Either is enough
         # to stop calling an earning action valueless; neither is inferred.
         'valueVerified': True if (a['id'] in verified_value_ids
                                   or a['id'] in set(recorded_value_ids)) else None,
         'valueEvidence': ('reviewed' if a['id'] in verified_value_ids
                           else 'recorded' if a['id'] in set(recorded_value_ids)
                           else '')}
        for a in actions['items']]}
