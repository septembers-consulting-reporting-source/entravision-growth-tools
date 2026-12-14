"""Bounded Manage mutations. All operations are compiled here, never posted by the browser."""
import json
import re
import unicodedata
import requests
from .. import auth, config
from . import guards, audit


# Round 148 (T148O): what a real send ended as when it was not applied.
# 408 (the request timed out before Google read it) and 499 (CANCELLED in
# Google's mapping) are 4xx answers that do not say Google did not act, so
# they are unknown, never a refusal (review TR-148O-4).
UNANSWERED = frozenset((408, 499))
NOT_SIGNED_IN = 'September could not sign in to Google Ads, so nothing was sent.'


# Round 148 (T148O): Google's own sentence out of an error body. This is the
# extraction the portal has used for read errors since round 5o
# (studio_host._google_message, which now calls this), moved here so the
# writer carries the same words when Google refuses a real send. It lives in
# this module because deploy.sh stages it for the portal; nothing in it is new.
#
# The outer envelope says "Request contains an invalid argument", which is
# true of every refusal and useful for none of them. When Google also named
# the actual reason, the envelope is noise in front of the answer.
GOOGLE_ENVELOPE = {"Request contains an invalid argument.",
            "Request had invalid authentication credentials.",
            "The caller does not have permission.",
            "Internal error encountered.", "Bad Request"}


def google_sentence(body: str) -> str:
    """Google's actual words, out of the envelope, bounded. The round 5
    doctrine: an inner error code is never lost to a truncation cap."""
    try:
        doc = json.loads(body)
    except ValueError:
        return body[:300]
    found: list = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "message" and isinstance(value, str):
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(doc)
    messages = [m.strip() for m in dict.fromkeys(found) if m.strip()]
    specific = [m for m in messages if m not in GOOGLE_ENVELOPE]
    detail = "; ".join(specific or messages)
    return detail[:500] if detail else body[:300]


def google_reasons(body: str, limit: int = 560, each: int = 300) -> str:
    """Round 767 (src06-3): Google's own reason sentences out of a refusal
    body, extracted first and bounded after. Each reason is kept whole, in
    Google's order, as many as fit in `limit` characters, then "and N more".
    A body that is not JSON, or one that names no reason, gives ''
    so the caller says so in its own short sentence; the raw body is never
    returned, so nothing but Google's sentences can reach a person."""
    try:
        doc = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return ''
    found: list = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "message" and isinstance(value, str):
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    try:
        walk(doc)
    except RecursionError:  # a body nested too deep to read names no reason
        return ''
    clean = [' '.join(''.join(' ' if unicodedata.category(ch)[0] in 'CZ' else ch for ch in m).split())
             for m in found]
    messages = [m for m in dict.fromkeys(clean) if m]
    reasons = [m for m in messages if m not in GOOGLE_ENVELOPE] or messages
    # One reason longer than `each` is closed at a word and says it was cut.
    reasons = [m if len(m) <= each else m[:each].rsplit(' ', 1)[0] + ' (cut short)' for m in reasons]
    kept: list = []
    for i, reason in enumerate(reasons):
        rest = len(reasons) - i - 1
        tail = f' and {rest} more' if rest else ''
        if kept and len(' '.join(kept + [reason])) + len(tail) > limit:
            break
        kept.append(reason)
    more = len(reasons) - len(kept)
    return ' '.join(kept) + (f' and {more} more' if more else '')


class GoogleRefused(RuntimeError):
    """Google answered the real send and refused it. The request is all or
    nothing (partialFailure False), so nothing in it was applied. Carries
    Google's own sentence, and the response, so the portal's
    host._read_error reads the same words from it."""
    outcome = 'refused'

    def __init__(self, sentence, response=None, why='', by='google'):
        super().__init__(sentence)
        # `by`: 'google' when Google answered and refused; 'september' when
        # September's own step failed before anything was sent (the sign
        # in), which is never told in Google's words (review TR-148O-5).
        self.sentence, self.response, self.why, self.by = sentence, response, why, by


class GoogleUnknown(RuntimeError):
    """No answer that says what happened. The change may or may not be in
    the account: it is read back, never sent again automatically."""
    outcome = 'unknown'


def ident(value):
    value = str(value or '')
    if not re.fullmatch(r'[0-9]+', value):
        raise ValueError('Choose a numeric account resource ID.')
    return value


# Google's own enumerations, spelled out rather than accepted from a browser.
# An allowlist is the difference between a field Google understands and a
# string that fails at mutate time with an enum error nobody can read.
# A structured snippet header is a predefined STRING, not an enum. Sending
# SERVICE_CATALOG earns "The input string value is invalid for the associated
# field"; the value Google wants is "Service catalog". These are the English
# headers; the header has to match the campaign's language, which is why the
# create panel will offer them rather than let anyone type one.
SNIPPET_HEADERS = (
    'Amenities', 'Brands', 'Courses', 'Degree programs', 'Destinations',
    'Featured hotels', 'Insurance coverage', 'Models', 'Neighborhoods',
    'Service catalog', 'Shows', 'Styles', 'Types')
PRICE_TYPES = frozenset((
    'BRANDS', 'EVENTS', 'LOCATIONS', 'NEIGHBORHOODS', 'PRODUCT_CATEGORIES',
    'PRODUCT_TIERS', 'SERVICES', 'SERVICE_CATEGORIES', 'SERVICE_TIERS'))
PRICE_QUALIFIERS = frozenset(('UNSPECIFIED', 'FROM', 'UP_TO', 'AVERAGE'))
PRICE_UNITS = frozenset((
    'UNSPECIFIED', 'PER_HOUR', 'PER_DAY', 'PER_WEEK', 'PER_MONTH',
    'PER_YEAR', 'PER_NIGHT'))
PROMOTION_OCCASIONS = frozenset((
    'NEW_YEARS', 'CHINESE_NEW_YEAR', 'VALENTINES_DAY', 'EASTER',
    'MOTHERS_DAY', 'FATHERS_DAY', 'LABOR_DAY', 'BACK_TO_SCHOOL',
    'HALLOWEEN', 'BLACK_FRIDAY', 'CYBER_MONDAY', 'CHRISTMAS',
    'BOXING_DAY', 'INDEPENDENCE_DAY', 'NATIONAL_DAY', 'END_OF_SEASON',
    'WINTER_SALE', 'SUMMER_SALE', 'FALL_SALE', 'SPRING_SALE',
    'RAMADAN', 'EID_AL_FITR', 'EID_AL_ADHA', 'SINGLES_DAY',
    'WOMENS_DAY', 'HOLI', 'PARENTS_DAY', 'ST_NICHOLAS_DAY',
    'CARNIVAL', 'EPIPHANY', 'ROSH_HASHANAH', 'PASSOVER', 'HANUKKAH',
    'DIWALI', 'NAVRATRI', 'SONGKRAN', 'YEAR_END_GIFT'))
ASSET_FIELD_TYPES = frozenset((
    'SITELINK', 'CALLOUT', 'STRUCTURED_SNIPPET', 'CALL', 'PRICE',
    'PROMOTION', 'LOCATION', 'MOBILE_APP', 'HOTEL_CALLOUT', 'IMAGE',
    'BUSINESS_NAME', 'HEADLINE', 'DESCRIPTION', 'LONG_HEADLINE',
    'LOGO', 'LANDSCAPE_LOGO', 'MARKETING_IMAGE', 'SQUARE_MARKETING_IMAGE',
    'PORTRAIT_MARKETING_IMAGE', 'YOUTUBE_VIDEO'))


def _bounded(plan, key, label, low, high):
    """One trimmed string, refused by name when it is the wrong length."""
    value = str(plan.get(key) or '').strip()
    if not low <= len(value) <= high:
        raise ValueError(f'{label} must contain {low} to {high} characters.')
    return value


def _https(value):
    """A landing page Google will accept: https, a host, no credentials."""
    from urllib.parse import urlparse
    raw = str(value or '').strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname \
            or parsed.username or parsed.password:
        raise ValueError('Enter a landing page URL without a username or password.')
    return raw


# Round 1014 (O6 slice A): the responsive search ad text checks, shared by
# edit-ad and create-ad so the two cannot drift. They are exactly the checks
# edit-ad has always made, with the same sentences: 3 to 15 headlines of up
# to 30 characters, 2 to 4 descriptions of up to 90, pins only in the
# positions Google has for each, and exactly one http or https final URL
# with no username or password in it.
RSA_LIMITS = {'headlines': (3, 15, 30), 'descriptions': (2, 4, 90)}
RSA_PINS = {'headlines': ('HEADLINE_1', 'HEADLINE_2', 'HEADLINE_3'),
            'descriptions': ('DESCRIPTION_1', 'DESCRIPTION_2')}
# Display paths, as the Search builder (search.PATH_CHARS) has them.
RSA_PATH_CHARS = 15


def rsa_assets(plan, key):
    """The plan's headlines or descriptions, checked and cleaned."""
    low, high, limit = RSA_LIMITS[key]
    values = plan.get(key)
    if not isinstance(values,list) or not low <= len(values) <= high: raise ValueError(f'Invalid {key} count.')
    clean=[]
    for item in values:
        if not isinstance(item,dict): raise ValueError('Invalid text asset.')
        text=str(item.get('text') or '').strip()
        if not text or len(text)>limit: raise ValueError(f'{key} text exceeds {limit} characters or is empty.')
        result={'text':text}
        pin=item.get('pinnedField')
        if pin and pin!='UNSPECIFIED':
            if pin not in RSA_PINS[key]: raise ValueError('Invalid pin position.')
            result['pinnedField']=pin
        clean.append(result)
    return clean


def rsa_final_urls(plan):
    """The plan's one final URL, checked. Returned as the plan gave it."""
    from urllib.parse import urlparse
    urls=plan.get('finalUrls')
    if not isinstance(urls,list) or len(urls)!=1 or not isinstance(urls[0],str): raise ValueError('Enter one final URL.')
    url=urlparse(urls[0])
    if url.scheme not in ('https','http') or not url.hostname or url.username or url.password: raise ValueError('Enter a valid final URL.')
    return urls


def rsa_paths(plan):
    """Optional display paths for a new ad (create-ad only; edit-ad never
    sent paths and still does not). Up to 15 characters each, and a second
    path only with a first, as the Search builder checks them."""
    out = {}
    for key, label in (('path1', 'The first display path'), ('path2', 'The second display path')):
        value = plan.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f'{label} must be text.')
        value = value.strip()
        if '/' in value or any(unicodedata.category(c).startswith('C') for c in value):
            raise ValueError(f'{label} cannot contain a slash or hidden characters.')
        if len(value) > RSA_PATH_CHARS:
            raise ValueError(f'{label} is up to {RSA_PATH_CHARS} characters.')
        if value:
            out[key] = value
    if 'path2' in out and 'path1' not in out:
        raise ValueError('A second display path needs a first one.')
    return out


def compile_operations(customer, plan):
    customer = ident(customer)
    if not isinstance(plan, dict): raise ValueError('A change object is required.')
    kind = plan.get('action')
    def rn(resource, value): return f'customers/{customer}/{resource}/{ident(value)}'
    def keyword():
        text = str(plan.get('text') or '').strip()
        match = plan.get('matchType')
        if not text or len(text) > 80: raise ValueError('Keyword text must contain 1 to 80 characters.')
        if match not in ('EXACT', 'PHRASE', 'BROAD'): raise ValueError('Choose a keyword match type.')
        return {'text': text, 'matchType': match}
    if kind == 'set-counting':
        # Round 142: a Google Ads native conversion action's count, one per
        # click for a lead. An action imported from GA4 takes its count from
        # GA4 and Google Ads refuses this change there; verify_targets says so
        # before Google is asked.
        if plan.get('countingType') not in ('ONE_PER_CLICK', 'MANY_PER_CLICK'):
            raise ValueError('Choose one per click or every conversion.')
        return [{'conversionActionOperation': {'update': {'resourceName': rn('conversionActions', plan.get('id')),
                                                          'countingType': plan['countingType']},
                                               'updateMask': 'counting_type'}}]
    if kind == 'set-status':
        entity = plan.get('entity')
        mapping = {'campaigns':('campaignOperation','campaigns'), 'adgroups':('adGroupOperation','adGroups'), 'ads':('adGroupAdOperation','adGroupAds'), 'keywords':('adGroupCriterionOperation','adGroupCriteria')}
        if entity not in mapping or plan.get('status') not in ('ENABLED','PAUSED','REMOVED'):
            raise ValueError('Choose a supported entity and status.')
        op, resource = mapping[entity]
        id = ident(plan.get('id'))
        if entity in ('ads','keywords'): id = ident(plan.get('adGroupId')) + '~' + id
        name = f'customers/{customer}/{resource}/{id}'
        if plan['status'] == 'REMOVED': return [{op:{'remove':name}}]
        return [{op:{'update':{'resourceName':name,'status':plan['status']},'updateMask':'status'}}]
    if kind == 'update-account':
        # Round 64 (Jefe): "should be able to add account level settings ...
        # the tracking url". Google does not accept a customer update through
        # googleAds:mutate at all. MutateOperation carries no customer
        # operation, so this one change has to go to CustomerService at
        # customers/{id}:mutate. It is compiled here anyway, in the same
        # shape as everything else, so it passes through the same approval,
        # the same diff against what was approved, and the same audit. The
        # send is the only part that branches, and execute() says why.
        update = {'resourceName': f'customers/{customer}'}
        mask = []

        template = plan.get('trackingUrlTemplate')
        if template is not None:
            template = str(template).strip()
            if template:
                # Google's own rule, and the one that costs the most when it
                # is missed: a tracking template that does not carry the
                # landing page sends every click to the tracker and nowhere
                # else. {lpurl} is how the landing page gets back in.
                if '{lpurl}' not in template.lower():
                    raise ValueError('A tracking template must contain {lpurl}, '
                                     'or clicks never reach the landing page.')
                if len(template) > 2048:
                    raise ValueError('A tracking template is up to 2,048 characters.')
                _https(template.split('{lpurl}')[0] or 'https://example.test/')
            update['trackingUrlTemplate'] = template
            mask.append('tracking_url_template')

        suffix = plan.get('finalUrlSuffix')
        if suffix is not None:
            suffix = str(suffix).strip().lstrip('?&')
            if len(suffix) > 2048:
                raise ValueError('A final URL suffix is up to 2,048 characters.')
            update['finalUrlSuffix'] = suffix
            mask.append('final_url_suffix')

        for key, field, path in (
                ('autoTagging', 'autoTaggingEnabled', 'auto_tagging_enabled'),):
            if plan.get(key) is not None:
                if plan[key] not in (True, False):
                    raise ValueError('Auto tagging is on or off.')
                update[field] = plan[key]
                mask.append(path)

        calls = {}
        for key, field, path in (
                ('callReporting', 'callReportingEnabled',
                 'call_reporting_setting.call_reporting_enabled'),
                ('callConversionReporting', 'callConversionReportingEnabled',
                 'call_reporting_setting.call_conversion_reporting_enabled')):
            if plan.get(key) is not None:
                if plan[key] not in (True, False):
                    raise ValueError('Call reporting is on or off.')
                calls[field] = plan[key]
                mask.append(path)
        if calls:
            update['callReportingSetting'] = calls

        if not mask:
            raise ValueError('Change at least one account setting.')
        return [{'customerOperation': {'update': update,
                                       'updateMask': ','.join(mask)}}]
    if kind == 'edit-ad':
        # Round 1014 (O6 slice A): the text checks live in rsa_final_urls
        # and rsa_assets, shared with create-ad so the two cannot drift.
        # The order is the one edit-ad always had: the final URL, then the
        # ad id, then headlines, then descriptions, so the first sentence a
        # bad plan gets is unchanged.
        urls = rsa_final_urls(plan)
        ad={'resourceName':rn('ads',plan.get('id')),'finalUrls':urls,
            'responsiveSearchAd':{'headlines':rsa_assets(plan,'headlines'),'descriptions':rsa_assets(plan,'descriptions')}}
        return [{'adOperation':{'update':ad,'updateMask':'final_urls,responsive_search_ad.headlines,responsive_search_ad.descriptions'}}]
    if kind == 'create-ad':
        # Round 1014 (O6 slice A; Jefe, Nov 30: "An ad copy suggestion makes
        # a new paused ad beside the serving ad by default, instead of
        # overwriting it, so the measurement has a comparison"). A new
        # responsive search ad in an ad group that already exists. It is
        # ALWAYS created PAUSED: there is no way to ask for ENABLED here, so
        # a new ad never starts serving as a side effect of being created.
        # The ad group is checked against the account (exists, not removed,
        # a standard ad group of a Search campaign) in
        # manage_actions.verify_targets.
        if 'status' in plan and plan.get('status') is not None and plan.get('status') != 'PAUSED':
            raise ValueError('A new ad is always created paused. Leave the status out or choose paused.')
        group = rn('adGroups', plan.get('adGroupId'))
        # Round 1015 (O6 slice B): an ad copy suggestion names the serving ad
        # the new ad sits beside, for the later comparison. It is a record
        # only: checked to be an id when present, and never part of the
        # operation below.
        if plan.get('servingAdId') is not None:
            ident(plan.get('servingAdId'))
        urls = rsa_final_urls(plan)
        # Review of round 1014, create-ad only (edit-ad is unchanged): the
        # raw URL is what is sent, and urlparse quietly drops tabs, line
        # breaks and leading spaces, so a URL carrying one would be sent as
        # typed and then never match on the read back. Refused instead.
        if any(c.isspace() or unicodedata.category(c).startswith('C') for c in urls[0]):
            raise ValueError('Enter a final URL without spaces or hidden characters.')
        rsa = {'headlines': rsa_assets(plan, 'headlines'), 'descriptions': rsa_assets(plan, 'descriptions')}
        for key in ('headlines', 'descriptions'):
            if any(not isinstance(item.get('text'), str) for item in plan[key]):
                raise ValueError('Each headline and description must be written as text.')
        rsa.update(rsa_paths(plan))
        return [{'adGroupAdOperation': {'create': {'adGroup': group, 'status': 'PAUSED',
                                                   'ad': {'finalUrls': urls, 'responsiveSearchAd': rsa}}}}]
    if kind == 'create-adgroup':
        # 2026-09-14 (Jefe): until now an ad group could only be created as
        # part of a whole new campaign in the builder, so there was no way to
        # add one to a campaign that already exists. Same posture as the
        # builder: it arrives PAUSED, because a new ad group that starts
        # serving the moment it is created is a spend decision nobody
        # reviewed. The channel is checked against the campaign upstream in
        # manage_actions.verify_targets; SEARCH_STANDARD is the only ad group
        # type this path builds.
        name = str(plan.get('name') or '').strip()
        if not name or len(name) > 255:
            raise ValueError('Ad group name must contain 1 to 255 characters.')
        group = {'campaign': rn('campaigns', plan.get('campaignId')),
                 'name': name, 'status': 'PAUSED', 'type': 'SEARCH_STANDARD'}
        # 2026-09-14 (Jefe): "it had cpc when creating the new ad group that is
        # wrong because the bidding strategy it wouldn't be that if its tcpa
        # then it needs to have the tcpa i want same with troas".
        #
        # Correct. An ad group can only override what its campaign's strategy
        # actually uses: a CPC bid under manual CPC or maximize clicks, a
        # target CPA under target CPA, a target ROAS under target ROAS, and
        # nothing at all under maximize conversions or conversion value. The
        # parent's strategy is checked upstream in
        # manage_actions.verify_targets, which refuses an override the campaign
        # cannot use. Here each override is bounded on its own terms.
        overrides = {
            'cpcBidMicros': ('the maximum CPC bid', 1, 1_000_000_000, int),
            'targetCpaMicros': ('the target CPA', 1, 1_000_000_000, int),
            'targetRoas': ('the target ROAS', 0.01, 1000.0, float),
        }
        given = [k for k in overrides if plan.get(k) is not None and plan.get(k) != '']
        if len(given) > 1:
            raise ValueError('An ad group carries one bid override, not several.')
        for key in given:
            label, low, high, cast = overrides[key]
            try:
                value = cast(plan[key])
            except (TypeError, ValueError):
                raise ValueError(f'Enter {label} as a number.') from None
            if not low <= value <= high:
                raise ValueError(f'{label.capitalize()} must be between {low} and {high}.')
            group[key] = value
        return [{'adGroupOperation': {'create': group}}]
    if kind == 'set-budget':
        # Round 120 (Jefe, Sep 25 2026: budget writes, "yes i agree"). One
        # campaign budget's average daily amount, the operation the pacing
        # plan's reviewed intent names. The resource is this account's own
        # budget and the amount a whole number of the currency's cents; the
        # route before this compares the before value it read seconds ago,
        # holds the client's ceiling and asks twice for a large raise.
        resource = str(plan.get('resource') or '')
        if not re.fullmatch(rf'customers/{customer}/campaignBudgets/[0-9]+', resource):
            raise ValueError("Choose this account's own campaign budget.")
        micros = plan.get('amountMicros')
        if isinstance(micros, bool) or not isinstance(micros, int) or micros <= 0:
            raise ValueError('A daily budget is a positive amount.')
        if micros % 10000:
            raise ValueError('A budget moves in whole cents of the account currency.')
        return [{'campaignBudgetOperation': {'update': {'resourceName': resource, 'amountMicros': str(micros)},
                                             'updateMask': 'amount_micros'}}]
    if kind == 'create-list':
        name = str(plan.get('name') or '').strip()
        if not name or len(name) > 255: raise ValueError('List name must contain 1 to 255 characters.')
        return [{'sharedSetOperation': {'create': {'name': name, 'type': 'NEGATIVE_KEYWORDS'}}}]
    # Round 77: a negative on the campaign itself, which is what the editor
    # builds when a person aims a change at a campaign rather than at one of
    # its ad groups or at a shared list. Google keeps campaign negatives on
    # campaign_criterion, not on the shared set resource, so this is its own
    # operation rather than a variant of the list one.
    if kind == 'exclude-campaign-term':
        return [{'campaignCriterionOperation': {'create': {
            'campaign': rn('campaigns', plan.get('campaignId')),
            'negative': True, 'keyword': keyword()}}}]
    if kind == 'add-negative':
        return [{'sharedCriterionOperation': {'create': {'sharedSet': rn('sharedSets', plan.get('listId')), 'keyword': keyword()}}}]
    if kind == 'remove-negative':
        resource = f"customers/{customer}/sharedCriteria/{ident(plan.get('listId'))}~{ident(plan.get('criterionId'))}"
        return [{'sharedCriterionOperation': {'remove': resource}}]
    if kind == 'attach-list':
        return [{'campaignSharedSetOperation': {'create': {'campaign': rn('campaigns',plan.get('campaignId')), 'sharedSet':rn('sharedSets',plan.get('listId'))}}}]
    if kind == 'detach-list':
        resource = f"customers/{customer}/campaignSharedSets/{ident(plan.get('campaignId'))}~{ident(plan.get('listId'))}"
        return [{'campaignSharedSetOperation': {'remove': resource}}]
    if kind in ('add-keyword','exclude-term'):
        return [{'adGroupCriterionOperation': {'create': {
            'adGroup': rn('adGroups',plan.get('adGroupId')), 'keyword': keyword(),
            **({'negative': True} if kind == 'exclude-term' else {'status':'PAUSED'})}}}]
    # ---------------------------------------------------------------- assets
    #
    # 2026-09-14 (Jefe): sitelinks, callouts, structured snippets, call, price
    # and promotion assets. Each is its own asset kind with its own required
    # fields, created once and then LINKED at the level it should serve:
    # the account (every campaign), a campaign, or an ad group. Creating and
    # linking are separate operations on purpose, because the same asset is
    # meant to be reused rather than duplicated per campaign.
    #
    # Location assets are deliberately absent. Google does not create them by
    # mutate: they come from a linked Google Business Profile through a
    # location asset set, and pretending otherwise would build a button that
    # cannot work. `link-asset` will attach one that already exists.
    if kind == 'create-sitelink':
        link_text = _bounded(plan, 'linkText', 'Sitelink text', 1, 25)
        asset = {'finalUrls': [_https(plan.get('finalUrl'))],
                 'sitelinkAsset': {'linkText': link_text}}
        for field, label in (('description1', 'First description'),
                             ('description2', 'Second description')):
            if str(plan.get(field) or '').strip():
                asset['sitelinkAsset'][field] = _bounded(plan, field, label, 1, 35)
        # Google takes both descriptions or neither.
        pair = [f for f in ('description1', 'description2') if f in asset['sitelinkAsset']]
        if len(pair) == 1:
            raise ValueError('A sitelink takes both description lines or neither.')
        return [{'assetOperation': {'create': asset}}]
    if kind == 'create-callout':
        return [{'assetOperation': {'create': {
            'calloutAsset': {'calloutText': _bounded(plan, 'text', 'Callout text', 1, 25)}}}}]
    if kind == 'create-snippet':
        header = str(plan.get('header') or '').strip()
        if header not in SNIPPET_HEADERS:
            raise ValueError('Choose one of Google\'s structured snippet headers.')
        values = [str(v).strip() for v in (plan.get('values') or []) if str(v).strip()]
        if not 3 <= len(values) <= 10:
            raise ValueError('A structured snippet takes 3 to 10 values.')
        if any(len(v) > 25 for v in values):
            raise ValueError('Each structured snippet value is at most 25 characters.')
        return [{'assetOperation': {'create': {
            'structuredSnippetAsset': {'header': header, 'values': values}}}}]
    if kind == 'create-call':
        country = str(plan.get('countryCode') or '').strip().upper()
        if not re.fullmatch(r'[A-Z]{2}', country):
            raise ValueError('Enter the two letter country code for the phone number.')
        phone = str(plan.get('phoneNumber') or '').strip()
        if not re.fullmatch(r'[0-9 ()+.-]{7,20}', phone):
            raise ValueError('Enter a phone number Google can dial.')
        return [{'assetOperation': {'create': {'callAsset': {
            'countryCode': country, 'phoneNumber': phone,
            'callConversionReportingState': 'USE_ACCOUNT_LEVEL_CALL_CONVERSION_ACTION'}}}}]
    if kind == 'create-price':
        ptype = str(plan.get('priceType') or '').strip()
        if ptype not in PRICE_TYPES:
            raise ValueError('Choose what the price asset is listing.')
        qualifier = str(plan.get('qualifier') or 'UNSPECIFIED').strip()
        if qualifier not in PRICE_QUALIFIERS:
            raise ValueError('Choose a price qualifier, or none.')
        currency = str(plan.get('currency') or '').strip().upper()
        if not re.fullmatch(r'[A-Z]{3}', currency):
            raise ValueError('Enter the three letter currency code.')
        offerings = plan.get('offerings') or []
        if not 3 <= len(offerings) <= 8:
            raise ValueError('A price asset takes 3 to 8 items.')
        built = []
        for item in offerings:
            if not isinstance(item, dict):
                raise ValueError('Invalid price item.')
            head = str(item.get('header') or '').strip()
            desc = str(item.get('description') or '').strip()
            if not head or len(head) > 25:
                raise ValueError('Each price item needs a header of 1 to 25 characters.')
            if not desc or len(desc) > 25:
                raise ValueError('Each price item needs a description of 1 to 25 characters.')
            try:
                micros = int(round(float(str(item.get('amount')).replace(',', '')) * 1_000_000))
            except (TypeError, ValueError):
                raise ValueError('Enter each price as a plain amount.') from None
            if micros <= 0:
                raise ValueError('Each price must be greater than zero.')
            unit = str(item.get('unit') or 'UNSPECIFIED').strip()
            if unit not in PRICE_UNITS:
                raise ValueError('Choose a price unit, or none.')
            # Google names this one in the singular on a price offering, and
            # refuses finalUrls outright: "Unknown name \"finalUrls\" at
            # ...price_asset.price_offerings[0]: Cannot find field."
            offering = {'header': head, 'description': desc,
                        'price': {'amountMicros': str(micros), 'currencyCode': currency},
                        'finalUrl': _https(item.get('finalUrl') or plan.get('finalUrl'))}
            if unit != 'UNSPECIFIED':
                offering['unit'] = unit
            built.append(offering)
        asset = {'priceAsset': {'type': ptype, 'languageCode': str(plan.get('languageCode') or 'en'),
                                'priceOfferings': built}}
        if qualifier != 'UNSPECIFIED':
            asset['priceAsset']['priceQualifier'] = qualifier
        return [{'assetOperation': {'create': asset}}]
    if kind == 'create-promotion':
        target = _bounded(plan, 'promotionTarget', 'What the promotion applies to', 1, 25)
        promo = {'promotionTarget': target,
                 'languageCode': str(plan.get('languageCode') or 'en')}
        percent = str(plan.get('percentOff') or '').strip()
        amount = str(plan.get('amountOff') or '').strip()
        if bool(percent) == bool(amount):
            raise ValueError('A promotion is either a percentage off or an amount off, not both and not neither.')
        if percent:
            try:
                value = float(percent)
            except ValueError:
                raise ValueError('Enter the percentage off as a number.') from None
            if not 0 < value <= 100:
                raise ValueError('The percentage off must be between 1 and 100.')
            promo['percentOff'] = str(int(round(value * 10_000)))
        else:
            currency = str(plan.get('currency') or '').strip().upper()
            if not re.fullmatch(r'[A-Z]{3}', currency):
                raise ValueError('Enter the three letter currency code.')
            try:
                micros = int(round(float(amount.replace(',', '')) * 1_000_000))
            except ValueError:
                raise ValueError('Enter the amount off as a plain amount.') from None
            if micros <= 0:
                raise ValueError('The amount off must be greater than zero.')
            promo['moneyAmountOff'] = {'amountMicros': str(micros), 'currencyCode': currency}
        occasion = str(plan.get('occasion') or '').strip()
        if occasion:
            if occasion not in PROMOTION_OCCASIONS:
                raise ValueError('Choose one of Google\'s promotion occasions, or none.')
            promo['occasion'] = occasion
        code = str(plan.get('promotionCode') or '').strip()
        if code:
            if len(code) > 20:
                raise ValueError('A promotion code is at most 20 characters.')
            promo['promotionCode'] = code
        for field, key, label in (('startDate', 'redemptionStartDate', 'start date'),
                                  ('endDate', 'redemptionEndDate', 'end date')):
            value = str(plan.get(field) or '').strip()
            if value:
                if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                    raise ValueError(f'Enter the redemption {label} as YYYY-MM-DD.')
                promo[key] = value
        if promo.get('redemptionStartDate') and promo.get('redemptionEndDate') \
                and promo['redemptionEndDate'] < promo['redemptionStartDate']:
            raise ValueError('The redemption end date must follow the start date.')
        return [{'assetOperation': {'create': {
            'finalUrls': [_https(plan.get('finalUrl'))], 'promotionAsset': promo}}}]
    if kind in ('link-asset', 'unlink-asset'):
        field_type = str(plan.get('fieldType') or '').strip()
        if field_type not in ASSET_FIELD_TYPES:
            raise ValueError('Choose what the asset should serve as.')
        asset_id = ident(plan.get('assetId'))
        level = str(plan.get('level') or '').strip()
        if level == 'account':
            op, resource = 'customerAssetOperation', f'customers/{customer}/customerAssets/{asset_id}~{field_type}'
            create = {'asset': rn('assets', asset_id), 'fieldType': field_type}
        elif level == 'campaign':
            parent = ident(plan.get('id'))
            op, resource = 'campaignAssetOperation', f'customers/{customer}/campaignAssets/{parent}~{asset_id}~{field_type}'
            create = {'campaign': rn('campaigns', parent), 'asset': rn('assets', asset_id),
                      'fieldType': field_type}
        elif level == 'adgroup':
            parent = ident(plan.get('id'))
            op, resource = 'adGroupAssetOperation', f'customers/{customer}/adGroupAssets/{parent}~{asset_id}~{field_type}'
            create = {'adGroup': rn('adGroups', parent), 'asset': rn('assets', asset_id),
                      'fieldType': field_type}
        else:
            raise ValueError('Choose the account, a campaign or an ad group.')
        if kind == 'unlink-asset':
            return [{op: {'remove': resource}}]
        return [{op: {'create': create}}]
    if kind == 'create-location':
        raise ValueError(
            'Location assets are not created here. Google builds them from a '
            'linked Google Business Profile, so the profile is linked to the '
            'account first and the locations arrive on their own. An existing '
            'location asset can be attached with link-asset.')
    raise ValueError('Unsupported Manage change.')


def execute(client, plan, actor, *, validate_only=True, run_id=''):
    """Round 132: run_id travels to every write_log row this call records
    (the Manage approval passes "ap_" + its document id), so a timeline mark,
    its write_log row, the approval and the follow up join both ways."""
    run_id = str(run_id or '')[:120]
    customer = str(client.get('gads_customer_id') or '').replace('-','')
    ops = compile_operations(customer, plan)
    req = guards.WriteRequest(client=client, action='manage_campaign', customer_id=customer,
                              operations=ops, dry_run=False)
    # Both modes require the same switches. Validation writes no account data.
    try: guards.check(req)
    except guards.WriteRefused as exc:
        audit.record(run_id=run_id, client_slug=client.get('client_slug',''), customer_id=customer,
                     action='manage_campaign', status='REFUSED', budget_micros=0,
                     payload={'operations':ops}, message=str(exc), actor=actor)
        raise
    return send_mutate(client, customer, ops, actor, action='manage_campaign', run_id=run_id,
                       validate_only=validate_only, message=str(plan.get('action')))


# Round 431: operations Google takes one at a time at their own address,
# outside googleAds:mutate (MutateOperation carries neither).
SINGLE_OPERATION = {'customerOperation': ':mutate',
                    'accountBudgetProposalOperation': '/accountBudgetProposals:mutate'}
ACCOUNT_BUDGET_ACTION = 'gads_account_budget_proposal'


class NotSendable(ValueError):
    """Round 431: the proposal is not one this writer sends; nothing left."""


def send_account_budget_proposal(client, body, actor, *, validate_only=True, run_id='', budget_micros=0):
    """Round 431 (item 1b round B): one account budget proposal, built by
    portal/account_budget_proposal.operation (`body` is its
    {"operation": {"create": ...}, "validateOnly": ...}; its own
    validateOnly is ignored, `validate_only` decides). The same guards as
    every Google write (the service switch, the client's write_enabled, the
    whole account fence), then send_mutate: VALIDATED, APPLIED, REFUSED or
    UNKNOWN, one write_log row each under ACCOUNT_BUDGET_ACTION and run_id.
    Round 435 (item 1b round C): a change, built by
    portal/account_budget_change.operation, is an UPDATE proposal
    ({"updateMask": ..., "create": {"proposalType": "UPDATE", ...}}) to one
    of this account's own account budgets; its mask may name only the
    proposed fields it carries. Nothing else is sent."""
    run_id = str(run_id or '')[:120]
    customer = re.sub(r'\D', '', str(client.get('gads_customer_id') or ''))
    operation = (body or {}).get('operation') if isinstance(body, dict) else None
    if not re.fullmatch(r'\d{10}', customer):
        raise NotSendable('No Google Ads account is connected.')
    kind = _account_budget_kind(operation, customer, run_id=run_id, budget_micros=budget_micros)
    message = {'UPDATE': 'change account budget', 'END': 'end account budget', 'REMOVE': 'remove account budget',
               'CANCEL': 'cancel account budget change'}.get(kind, 'create account budget')
    ops = [{'accountBudgetProposalOperation': operation}]
    req = guards.WriteRequest(client=client, action=ACCOUNT_BUDGET_ACTION, customer_id=customer,
                              operations=ops, budget_micros=int(budget_micros or 0), dry_run=False)
    try:
        guards.check(req)
    except guards.WriteRefused as exc:
        audit.record(run_id=run_id, client_slug=client.get('client_slug', ''), customer_id=customer,
                     action=ACCOUNT_BUDGET_ACTION, status='REFUSED', budget_micros=0,
                     payload={'operations': ops}, message=str(exc), actor=actor)
        raise
    return send_mutate(client, customer, ops, actor, action=ACCOUNT_BUDGET_ACTION, run_id=run_id,
                       validate_only=validate_only, message=message)


_UPDATE_MASKABLE = ('proposedSpendingLimitMicros', 'proposedSpendingLimitType', 'proposedStartDateTime',
                    'proposedEndDateTime', 'proposedEndTimeType', 'proposedPurchaseOrderNumber', 'proposedNotes')


def _account_budget_kind(operation, customer, *, run_id='', budget_micros=0):
    """'CREATE' or 'UPDATE' for an operation this writer sends; NotSendable
    for anything else (round 431's CREATE rules, round 435's UPDATE)."""
    if isinstance(operation, dict) and list(operation) == ['remove']:
        # Round 436: cancel a proposal waiting for approval, on this account.
        if (not re.fullmatch(rf'customers/{customer}/accountBudgetProposals/\d+', str(operation['remove'] or ''))
                or int(budget_micros or 0) != 0):
            raise NotSendable('The waiting change is not on this account.')
        return 'CANCEL'
    if not isinstance(operation, dict) or not isinstance(operation.get('create'), dict):
        raise NotSendable('Only a new account budget or a change to one is sent here.')
    create = operation['create']
    if list(operation) == ['create'] and create.get('proposalType') in ('END', 'REMOVE'):
        # Round 436: end a budget that started, or remove one that has not.
        if (sorted(create) != ['accountBudget', 'proposalType', 'proposedNotes'] or int(budget_micros or 0) != 0
                or not re.fullmatch(rf'customers/{customer}/accountBudgets/\d+', str(create['accountBudget'] or ''))):
            raise NotSendable('The account budget is not on this account.')
        # Round 499 (R445-1): the run's own note, exactly, as on a change.
        if (not re.fullmatch(r'abp_[0-9a-f]{20}', str(run_id or ''))
                or create.get('proposedNotes') != f'Account budget run {run_id}'):
            # Review TR499-2: say what is wrong.
            raise NotSendable('This is not the end or removal that was previewed. Preview it again.')
        return create['proposalType']
    if list(operation) == ['create'] and create.get('proposalType') == 'CREATE':
        setup = str(create.get('billingSetup') or '')
        if not re.fullmatch(rf'customers/{customer}/billingSetups/\d+', setup) or 'accountBudget' in create:
            raise NotSendable('The billing setup is not on this account.')
        return 'CREATE'
    if sorted(operation) == ['create', 'updateMask'] and create.get('proposalType') == 'UPDATE':
        budget = str(create.get('accountBudget') or '')
        if not re.fullmatch(rf'customers/{customer}/accountBudgets/\d+', budget) or 'billingSetup' in create:
            raise NotSendable('The account budget is not on this account.')
        mask = str(operation.get('updateMask') or '').split(',')
        fields = sorted(k for k in create if k not in ('proposalType', 'accountBudget'))
        # A change always keeps a purchase order number (Oct 16) and the run's note.
        po = create.get('proposedPurchaseOrderNumber')
        micros = create.get('proposedSpendingLimitMicros')
        bad = (len(set(mask)) != len(mask) or any(f not in _UPDATE_MASKABLE for f in mask) or sorted(mask) != fields
               or not isinstance(po, str) or not po.strip() or len(po) > 200
               or any(unicodedata.category(ch) in ('Cc', 'Cf', 'Zl', 'Zp') for ch in po)
               or create.get('proposedNotes') != f'Account budget run {run_id}'
               or not re.fullmatch(r'abp_[0-9a-f]{20}', str(run_id or ''))
               # S435-3: one of each pair, and the guards see the micros sent.
               or {'proposedSpendingLimitMicros', 'proposedSpendingLimitType'} <= set(mask)
               or {'proposedEndDateTime', 'proposedEndTimeType'} <= set(mask)
               or ('proposedSpendingLimitType' in mask and create.get('proposedSpendingLimitType') != 'INFINITE')
               or ('proposedEndTimeType' in mask and create.get('proposedEndTimeType') != 'FOREVER')
               or (micros is not None and (not re.fullmatch(r'[1-9]\d{0,20}', str(micros))
                                           or int(micros) != int(budget_micros or 0)))
               or (micros is None and int(budget_micros or 0) != 0))
        for key in ('proposedStartDateTime', 'proposedEndDateTime'):
            if key in create and not re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', str(create[key])):
                bad = True
        if bad:
            raise NotSendable('The change to the account budget is not one this writer sends.')
        return 'UPDATE'
    raise NotSendable('Only a new account budget or a change to one is sent here.')


def send_mutate(client, customer, ops, actor, *, action='manage_campaign', run_id='', validate_only=True,
                message=''):
    """Round 149: the send and its round 148 outcome split, for any writer
    whose operations are already compiled and guarded (execute, and the bid
    modifier approval). validate_only: Google checks the request and nothing
    is applied (VALIDATED, or VALIDATE_ERROR and the original exception). A
    real send: APPLIED with a receipt per operation, GoogleRefused (Google
    answered and refused; nothing applied) or GoogleUnknown (no answer that
    says what happened: read back by the caller, never resent). Every
    outcome is one write_log row under `action` and `run_id`."""
    run_id = str(run_id or '')[:120]
    # One exception, and Google forces it: a customer update is not a
    # MutateOperation, so googleAds:mutate cannot carry it. CustomerService
    # takes a single operation at its own address. Everything before this
    # line and everything after it is identical, which is the point: the
    # guard, the approval and the audit do not get a second implementation.
    # Round 431 (item 1b round B): an account budget proposal is the second
    # such case. AccountBudgetProposalService takes one operation at its own
    # address and answers result.resourceName, exactly like CustomerService.
    single = next((k for k in SINGLE_OPERATION if len(ops) == 1 and k in ops[0]), '')
    account_change = bool(single)
    if account_change:
        url = (f'https://googleads.googleapis.com/{config.GADS_API_VERSION}'
               f'/customers/{customer}{SINGLE_OPERATION[single]}')
        body = {'operation': ops[0][single], 'validateOnly': validate_only}
    else:
        url = (f'https://googleads.googleapis.com/{config.GADS_API_VERSION}'
               f'/customers/{customer}/googleAds:mutate')
        body = {'mutateOperations':ops, 'validateOnly':validate_only, 'partialFailure':False}
    slug = client.get('client_slug','')
    if validate_only:
        # Validation is unchanged by round 148: any failure is audited
        # VALIDATE_ERROR and the original exception goes back to the caller.
        try:
            response = requests.post(url,
                                     headers=auth.google_ads_headers(client),data=json.dumps(body),timeout=60)
            response.raise_for_status()
            result = response.json()
            if result.get('partialFailureError'): raise RuntimeError('Google reported a partial failure.')
        except Exception as exc:
            audit.record(run_id=run_id, client_slug=slug,customer_id=customer,
                         action=action,status='VALIDATE_ERROR',
                         budget_micros=0,payload=body,message=_validate_said(exc),actor=actor)
            raise
        names = ([n for n in [(result.get('result') or {}).get('resourceName')] if n] if account_change else
                 _receipts(result))
        audit.record(run_id=run_id, client_slug=slug,customer_id=customer,
                     action=action,status='VALIDATED',
                     budget_micros=0,payload=body,resource_names=names,
                     message=message,actor=actor)
        return {'status':'VALIDATED','resourceNames':names}
    # Round 148 (T148O, Jefe: "if it's rejected Google says so immediately,
    # my software should as well"). A real send has three outcomes:
    #   applied  Google returned a receipt for every operation;
    #   refused  Google answered and refused it (an HTTP 4xx, or a 200 that
    #            carries partialFailureError with no receipt at all). The
    #            request is atomic (partialFailure False), so nothing in it
    #            was applied: GoogleRefused, audited REFUSED with Google's
    #            own sentence;
    #   unknown  no answer that says what happened (a timeout, a broken
    #            connection, a 5xx, a body that cannot be read, a 200
    #            without a receipt for every operation): GoogleUnknown,
    #            audited UNKNOWN, read back by the caller, never resent.
    def refuse(sentence, response, why, by='google', detail=''):
        said = ('Google refused the change: ' + sentence) if by == 'google' else (
            'Not sent: ' + sentence + (f' ({detail})' if detail else ''))
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer, action=action,
                     status='REFUSED', budget_micros=0, payload=body, message=said[:500], actor=actor)
        raise GoogleRefused(sentence, response=response, why=why, by=by)

    def unknown(why, cause=None):
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer, action=action,
                     status='UNKNOWN', budget_micros=0, payload=body, message=str(why)[:500], actor=actor)
        raise GoogleUnknown(why) from cause

    try:
        headers = auth.google_ads_headers(client)
    except Exception as exc:
        # Nothing reached Google Ads: the sign in failed before the send.
        refuse(NOT_SIGNED_IN, None, 'not sent', by='september',
               detail=f'{type(exc).__name__}: {str(exc)[:200]}')
    try:
        response = requests.post(url, headers=headers, data=json.dumps(body), timeout=60)
    except Exception as exc:
        unknown(f'Google did not answer ({type(exc).__name__}: {str(exc)[:300]}).', exc)
    code = getattr(response, 'status_code', None)
    if isinstance(code, int) and 400 <= code < 500 and code not in UNANSWERED:
        refuse(google_sentence(_text(response)) or f'Google refused the change ({code}).', response,
               f'HTTP {code}')
    if isinstance(code, int) and not 200 <= code < 300:
        unknown(f'Google answered HTTP {code}, which does not say whether the change was applied.')
    if code is None:
        # A response without a status (never one from requests): only its
        # own check can say it failed, and a failure it reports is unknown.
        try:
            response.raise_for_status()
        except Exception as exc:
            unknown(f'Google answered with an error that does not say what happened ({type(exc).__name__}).',
                    exc)
    try:
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError('not an object')
    except Exception as exc:
        unknown(f'Google answered with a body September could not read ({type(exc).__name__}).', exc)
    if account_change:
        # CustomerService answers with the one resource it changed, under
        # its own key. An absent receipt is reported as absent rather than
        # invented.
        names = [n for n in [(result.get('result') or {}).get('resourceName')] if n]
    else:
        names = _receipts(result)
    if result.get('partialFailureError'):
        # An all or nothing request reports a refusal as an HTTP error, never
        # as a 200 carrying partialFailureError. An answer outside that
        # contract does not prove nothing was applied, so it is unknown and
        # read back (review TR-148O-4).
        unknown('Google answered with a partial failure, which an all or nothing request should never return, '
                'so it does not say what was applied: '
                + google_sentence(json.dumps({'error': result['partialFailureError']}))[:300])
    if len(names) != len(ops):
        unknown('Google did not return a resource receipt for every change. Check the account before retrying.'
                if not account_change else
                'Google did not return a receipt for the account change. Check the account before retrying.')
    audit.record(run_id=run_id, client_slug=slug,customer_id=customer,
                 action=action,status='APPLIED',
                 budget_micros=0,payload=body,resource_names=names,message=message,actor=actor)
    return {'status':'APPLIED','resourceNames':names}


def _receipts(result):
    return [v.get('resourceName') for row in (result.get('mutateOperationResponses') or [])
            if isinstance(row, dict) for v in row.values() if isinstance(v, dict) and v.get('resourceName')]


def _validate_said(exc) -> str:
    """Review S431-4 (round 472): the VALIDATE_ERROR row's words. When Google
    answered the check with an error body, its own sentence and the HTTP
    status, as a refused send records them; otherwise the exception as
    before (a sign in or connection failure, a partial failure). The
    exception itself goes back to the caller unchanged; nothing here raises."""
    try:
        return _validate_words(exc)
    except Exception:  # noqa: BLE001 - the audit row is written whatever happens
        return f'{type(exc).__name__}'[:500]


def _validate_words(exc) -> str:
    response = getattr(exc, 'response', None)
    code = getattr(response, 'status_code', None)
    body = _text(response) if response is not None else ''
    # Only Google's JSON error envelope: an HTML page or plain text keeps the
    # exception's own words.
    try:
        words = google_sentence(body) if isinstance(json.loads(body), dict) else ''
    except Exception:  # noqa: BLE001 - an unreadable body keeps the exception's words
        words = ''
    # Review R472-2: a body with no message of Google's keeps the exception's
    # words (google_sentence falls back to the raw body). Review R472-1: only
    # a refusal (4xx, not the unanswered codes); a 5xx is Google failing.
    if (words and words != body[:300] and isinstance(code, int) and 400 <= code < 500
            and code not in UNANSWERED):
        return f'Google did not accept the check: {words} (HTTP {code})'[:500]
    return str(exc)[:500]


def _text(response):
    try:
        return str(response.text or '')
    except Exception:  # noqa: BLE001
        return ''

