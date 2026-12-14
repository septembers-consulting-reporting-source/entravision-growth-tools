"""The PMax v2 plan compiler. Pure; it NEVER performs a mutation.

Round 33. Adapted from the september-pmax-builder-v2 candidate, with seven
corrections found in review. The caller supplies fresh, server owned
catalogs; `ctx` must never come from an HTTP body, and the output still has
to pass through the existing approval, guards and audit path before any
write.

The good idea this is built on, kept intact: every resource name in the
output comes from a catalog, never from the plan. The browser supplies
opaque ids and roles, and nothing else. Image dimensions are read from
Google rather than from the form, so a caller cannot claim a 300x300 logo
is 1200x628.

## What review corrected

* **An empty standard goal catalog silently produced zero disable
  operations.** The comment said "disable ALL standard goals so the exact
  custom set cannot be widened", and with no goals in the catalog the code
  disabled nothing while the fingerprint still asserted an exact set. That
  is a campaign quietly inheriting every account primary goal, with an
  approval screen saying the opposite. Coverage is now required, and the
  count of goals actually disabled rides in the fingerprint.
* **ACCOUNT_DEFAULT had no cross account check at all.** The conversion
  customer was pinned only inside the SELECTED_ACTIONS branch, so account
  default mode would compile happily against another account's actions.
* **The fingerprint presented unpinned goals as if they were pinned.** In
  account default mode NO operation writes those goals; the campaign
  optimises toward whatever is primary at serve time, which can change
  after approval. It now says so in a field, so no screen can render that
  list as a guarantee.
* **It was called a receipt.** In this codebase a receipt is evidence of a
  completed write. This is a pre validation fingerprint of what was
  approved, so it is named one.
* **apiVersion was optional**, which let an approval bind `null` while
  every other identity field was hard required.
* **Group names were compared before normalising**, so "Acme" and "Acme "
  passed the uniqueness check and compiled to two groups with the same
  literal name, for Google to reject with an opaque error.
* **url() validated the stripped value and returned the raw one**, the only
  field where the string checked and the string emitted differed.
* Merchant links now carry their STATE. An id proves a row exists; it does
  not prove the link was accepted, and a retail campaign built on a
  pending link serves nothing.
"""
from decimal import Decimal, InvalidOperation
from datetime import date
from urllib.parse import urlsplit

try:
    import geo_targeting
except ImportError:
    from portal import geo_targeting
import hashlib
import json
import re

class PlanError(ValueError):
    pass

def require(ok, message):
    if not ok:
        raise PlanError(message)

def text(value, maximum, label):
    require(isinstance(value, str) and 0 < len(value.strip()) <= maximum, f'{label}: enter 1–{maximum} characters.')
    return value.strip()

def amount(value, label, scale=1000000):
    require(isinstance(value, str) and re.fullmatch(r'\d{1,12}(\.\d{1,6})?', value), f'{label}: enter a positive decimal.')
    try:
        n = Decimal(value) * scale
    except InvalidOperation as e:
        raise PlanError(f'{label}: invalid decimal.') from e
    require(n > 0 and n <= 2**63-1 and (scale != 1000000 or n == n.to_integral_value()), f'{label}: outside supported range.')
    return int(n) if scale == 1000000 else float(n)

def catalog(ctx, name):
    value = ctx.get(name)
    require(isinstance(value, dict) and value.get('state') == 'complete' and isinstance(value.get('items'), list), f'{name} unavailable. Refresh the account connection and retry.')
    return value['items']

def choose(ctx, name, ident):
    found = [x for x in catalog(ctx, name) if x.get('id') == ident]
    require(len(found) == 1, f'{name}: selection is missing or ambiguous. Refresh and select again.')
    return found[0]

def url(value):
    cleaned = text(value, 2048, 'Final URL')
    try:
        u = urlsplit(cleaned)
        require(u.scheme == 'https' and bool(u.hostname) and not u.username and not u.password, 'Use an HTTPS URL without credentials.')
    except ValueError as e:
        raise PlanError('Use a valid HTTPS URL.') from e
    # The value that was checked is the value that is sent. Returning the
    # raw string here shipped trailing whitespace into finalUrls.
    return cleaned

def unique(values, minimum, maximum, chars, label):
    require(isinstance(values, list) and minimum <= len(values) <= maximum, f'{label}: provide {minimum}–{maximum} entries.')
    clean = [text(x, chars, label) for x in values]
    require(len(set(x.casefold() for x in clean)) == len(clean), f'{label}: remove duplicates.')
    return clean

def bidding(plan):
    mode = plan.get('bidding')
    require(mode in ('MAXIMIZE_CONVERSIONS', 'TARGET_CPA', 'MAXIMIZE_CONVERSION_VALUE', 'TARGET_ROAS'), 'Select a supported PMax bidding strategy.')
    if mode == 'TARGET_CPA':
        require(plan.get('targetRoasPercent') in (None, ''), 'Remove the inactive ROAS target.')
        return {'maximizeConversions': {'targetCpaMicros': str(amount(plan.get('targetCpa'), 'Target CPA'))}}
    if mode == 'TARGET_ROAS':
        require(plan.get('targetCpa') in (None, ''), 'Remove the inactive CPA target.')
        return {'maximizeConversionValue': {'targetRoas': amount(plan.get('targetRoasPercent'), 'Target ROAS', Decimal('.01'))}}
    require(plan.get('targetCpa') in (None, '') and plan.get('targetRoasPercent') in (None, ''), 'Remove targets when using an untargeted bidding strategy.')
    return {'maximizeConversions' if mode == 'MAXIMIZE_CONVERSIONS' else 'maximizeConversionValue': {}}

AUTOMATIONS = {
    'finalUrlExpansion': 'FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION',
    'textCustomization': 'TEXT_ASSET_AUTOMATION',
    'imageEnhancement': 'GENERATE_IMAGE_ENHANCEMENT',
    'landingPageImages': 'GENERATE_IMAGE_EXTRACTION',
    'videoEnhancement': 'GENERATE_ENHANCED_YOUTUBE_VIDEOS',
}
# Round 36: the numbers are Google's, from the Performance Max asset
# requirements table (developers.google.com/google-ads/api/performance-max/
# asset-requirements) and from common-errors, read in full and copied here
# rather than remembered. Text: (min, max, character limit). Image:
# (min width, min height, aspect ratio, min count, max count). Brand
# guidelines are disabled on every campaign this compiles, which is the
# only configuration in which BUSINESS_NAME, LOGO and LANDSCAPE_LOGO may be
# linked at the asset group level at all; with them enabled Google refuses
# the request with BRAND_ASSETS_NOT_LINKED_AT_CAMPAIGN_LEVEL.
TEXT_RULES = {'HEADLINE': (3,15,30), 'LONG_HEADLINE': (1,5,90), 'DESCRIPTION': (2,5,90), 'BUSINESS_NAME': (1,1,25)}
SHORT_DESCRIPTION_CHARS = 60   # AssetGroupError.SHORT_DESCRIPTION_REQUIRED
IMAGE_RULES = {'MARKETING_IMAGE': (600,314,1.91,1,20), 'SQUARE_MARKETING_IMAGE': (300,300,1,1,20), 'LOGO': (128,128,1,1,5),
               'PORTRAIT_MARKETING_IMAGE': (480,600,0.8,0,20), 'LANDSCAPE_LOGO': (512,128,4,0,20)}
VIDEO_MAX = 15                 # YOUTUBE_VIDEO, 0-15 per asset group
IMAGE_TOTAL_MAX = 20           # landscape + square + portrait combined per asset group. Round 104: Google refused 26 with ENABLED_IMAGE_ASSET_LINKS_PER_ASSET_GROUP and took 19; the per role caps alone allowed 60.
THEME_MAX, THEME_CHARS = 25, 80   # search themes per asset group (Google Ads help, "Add up to 25 unique search themes")
NEGATIVE_KEYWORD_MAX = 500     # OUR request budget. Google allows 10,000; a list that size belongs in a shared negative list in Google Ads.
EXCLUDED_URL_MAX = 100         # OUR request budget for negative WEBPAGE criteria.
KEYWORD_MATCH = ('EXACT', 'PHRASE', 'BROAD')

# Google's named Performance Max errors, with the fix the documentation
# gives for each. Surfaced next to Google's own message when validateOnly
# refuses a campaign, so the operator gets the action and not just the
# enum. Sourced from performance-max/common-errors and /troubleshooting.
GOOGLE_ERRORS = {
    'NOT_ENOUGH_MARKETING_IMAGE_ASSET': 'This asset group has fewer landscape images than Google requires (at least 1). Add one and validate again.',
    'NOT_ENOUGH_SQUARE_MARKETING_IMAGE_ASSET': 'This asset group has fewer square images than Google requires (at least 1). Add one and validate again.',
    'NOT_ENOUGH_LOGO_ASSET': 'This asset group has fewer logos than Google requires (at least 1). Add one and validate again.',
    'NOT_ENOUGH_HEADLINE_ASSET': 'Google requires at least 3 headlines in every asset group.',
    'NOT_ENOUGH_LONG_HEADLINE_ASSET': 'Google requires at least 1 long headline in every asset group.',
    'NOT_ENOUGH_DESCRIPTION_ASSET': 'Google requires at least 2 descriptions in every asset group.',
    'NOT_ENOUGH_BUSINESS_NAME_ASSET': 'Google requires exactly 1 business name in every asset group when brand guidelines are off.',
    'SHORT_DESCRIPTION_REQUIRED': 'At least one description must be 60 characters or fewer.',
    'FINAL_URL_SHOPPING_MERCHANT_HOME_PAGE_URL_DOMAINS_DIFFER': 'The asset group final URL is on a different domain from the Merchant Center account\'s website. Use a URL on the merchant\'s own domain.',
    'CANNOT_REMOVE_ALL_ASSET_GROUPS_FROM_CAMPAIGN': 'A campaign must always keep at least one active asset group.',
    'CANNOT_REMOVE_ALL_SIGNALS': 'Keep at least one signal on the asset group.',
    'BRAND_ASSETS_NOT_LINKED_AT_CAMPAIGN_LEVEL': 'Google expected the business name and logo at the campaign level, which means brand guidelines are on for this campaign. This builder links them per asset group with brand guidelines off; the request was not built the way it was compiled.',
    'REQUIRED_LOGO_ASSET_NOT_LINKED': 'Brand guidelines are on and no logo is linked at the campaign level.',
    'REQUIRED_BUSINESS_NAME_ASSET_NOT_LINKED': 'Brand guidelines are on and no business name is linked at the campaign level.',
    'CANNOT_TARGET_LANGUAGE': 'That language is not supported for the campaign\'s location. Choose another language or location.',
    'TOO_LONG': 'A text asset is over its character limit. Shorten it.',
    'ASPECT_RATIO_NOT_ALLOWED': 'An image has an aspect ratio Google does not accept for its role. Crop it to the role\'s ratio.',
    'DIMENSIONS_NOT_ALLOWED': 'An image is smaller than the minimum pixel size for its role.',
    'OPERATION_NOT_PERMITTED_FOR_CONTEXT': 'Google refused one of the settings in this context. Text customization needs a page feed asset set on the campaign; without one, leave text customization at its default.',
    'CANNOT_REMOVE_ALL_LOCATIONS_FROM_LOCAL_SERVICES_PMAX_CAMPAIGN': 'A Local Services campaign must keep at least one location.',
}

def explain_google_error(message):
    """The documented fix for every named Google error that appears in a
    message, in the order they appear. Empty when nothing is recognised;
    the message itself is never rewritten."""
    text_ = str(message or '')
    found = []
    for name, fix in GOOGLE_ERRORS.items():
        if name in text_ and fix not in found:
            found.append(fix)
    return found

def compile_plan(plan, ctx):
    """Return reviewed atomic operations and a receipt; fail before any write.

    Application caps: 100 groups, 1000 operations, 500 item IDs/group. These
    are our request budgets, not assertions of Google's service limits.
    """
    require(isinstance(plan,dict) and isinstance(ctx,dict), 'Plan and server context must be objects.')
    allowed={'schemaVersion','clientSlug','customerId','currency','contextRevision','name','status','budgetType','dailyBudget','startDate','endDate','bidding','goalMode','conversionActionIds','automation','locationId','languageId','locations','excludedLocations','geoTargetType','proximities','allCountries','assetGroups','targetCpa','targetRoasPercent','merchantId','feedLabel','lifecycleMode','newCustomerValue','euPoliticalAdvertising','negativeKeywords','excludedUrls'}
    require(set(plan)<=allowed, 'Unsupported campaign fields. Remove them or implement their mapping before publishing.')
    require(plan.get('schemaVersion') == 2, 'Use a version 2 campaign draft.')
    for key in ('clientSlug', 'customerId', 'currency', 'contextRevision'):
        require(bool(ctx.get(key)) and plan.get(key) == ctx[key], f'{key} changed. Reload and validate again.')
    customer = ctx['customerId']
    require(re.fullmatch(r'\d+', customer), 'Invalid account identifier.')
    rn = lambda kind, ident: f'customers/{customer}/{kind}/{ident}'
    require(ctx.get('accountCurrency') == ctx['currency'], 'Account currency differs from the draft.')
    require(plan.get('status') == 'PAUSED', 'Campaign must be created paused.')
    # Round 104: customer acquisition. STANDARD serves everyone. The two
    # acquisition modes compile to nothing here, because Google binds a
    # campaign to its acquisition goal in a separate service after the
    # campaign exists; they ride in the fingerprint so an approval covers
    # them, and the publish step applies them once the campaign is created.
    lifecycle_mode = plan.get('lifecycleMode', 'STANDARD') or 'STANDARD'
    require(lifecycle_mode in ('STANDARD', 'NEW_CUSTOMER_ONLY', 'BID_HIGHER_FOR_NEW'), 'Customer acquisition is all customers, new customers only, or bid higher for new customers.')
    new_customer_value = None
    if lifecycle_mode != 'STANDARD':
        new_customer_value = amount(plan.get('newCustomerValue'), 'New customer value')
    else:
        require(plan.get('newCustomerValue') in (None, ''), 'A new customer value only applies to a customer acquisition mode.')
    name = text(plan.get('name'),128,'Campaign name')
    # Round 47: a daily budget is an average per day and needs no dates; a
    # total campaign budget is spent over a fixed window, so it needs both a
    # start and an end date and compiles to period CUSTOM_PERIOD. Budget type
    # cannot change after creation. amount() already refuses anything that is
    # not a positive decimal, so there is no ceiling left to check.
    budget_type = plan.get('budgetType', 'DAILY')
    require(budget_type in ('DAILY', 'TOTAL'), 'Choose a daily or a total campaign budget.')
    budget = amount(plan.get('dailyBudget'), 'Budget')
    if budget_type == 'TOTAL':
        require(bool(plan.get('startDate')) and bool(plan.get('endDate')), 'A total campaign budget needs both a start date and an end date.')
    try:
        today = date.fromisoformat(ctx['accountToday'])
        start = date.fromisoformat(plan['startDate']) if plan.get('startDate') else today
        end = date.fromisoformat(plan['endDate']) if plan.get('endDate') else None
    except (KeyError, TypeError, ValueError) as e:
        raise PlanError('Account date or campaign dates unavailable. Reload and choose valid dates.') from e
    require(start >= today and (end is None or end >= start), 'Campaign dates are in the past or reversed.')
    groups = plan.get('assetGroups')
    require(isinstance(groups,list) and 1 <= len(groups) <= 100, 'Provide 1–100 asset groups.')
    require(all(isinstance(g,dict) for g in groups), 'Asset groups must be objects.')
    require(all(set(g)<={'name','finalUrl','copy','assets','searchThemes','audienceIds','products'} for g in groups), 'Unsupported asset group fields.')
    require(all(isinstance(g.get('name'),str) for g in groups), 'Name every asset group.')
    # Compare what will actually be SENT. The raw strings differ for
    # 'Acme' and 'Acme ', and both compile to a group literally named
    # 'Acme', which Google rejects with an error nobody can act on.
    require(len({str(g.get('name')).strip().casefold() for g in groups}) == len(groups), 'Asset group names must be unique.')
    strategy = bidding(plan)
    disabled = 0
    mode = plan.get('goalMode')
    require(mode in ('ACCOUNT_DEFAULT','SELECTED_ACTIONS'), 'Choose account goals or selected conversion actions.')
    # Both modes, not one. The candidate pinned the conversion account only
    # inside SELECTED_ACTIONS, so account default mode would compile
    # against another account's actions and put them in the fingerprint.
    require(ctx.get('conversionCustomerId') == customer, 'Cross-account conversion tracking: configure a custom goal in the conversion account first. This atomic builder cannot create it in another account.')
    if mode == 'SELECTED_ACTIONS':
        ids = unique(plan.get('conversionActionIds'),1,100,128,'Conversion actions')
        goals = [choose(ctx,'conversionActions',x) for x in ids]
    else:
        require(not plan.get('conversionActionIds'), 'Account default mode cannot also select conversion actions.')
        goals = [x for x in catalog(ctx,'conversionActions') if x.get('accountPrimary') is True]
        require(bool(goals), 'No verified account primary conversion actions. Refresh conversion settings.')
    if plan['bidding'] in ('MAXIMIZE_CONVERSION_VALUE','TARGET_ROAS'):
        require(all(x.get('valueVerified') is True for x in goals), 'Conversion values are not verified for every selected goal. Verify tracking values before value bidding.')
    for goal in goals:
        require(goal.get('enabled') is True and re.fullmatch(r'customers/\d+/conversionActions/\d+',goal.get('resourceName','')), 'A selected conversion action is disabled or has no resource name.')
    auto = plan.get('automation')
    require(isinstance(auto,dict) and set(auto)==set(AUTOMATIONS) and all(type(v) is bool for v in auto.values()), 'Choose each asset optimization setting explicitly.')
    supported = ctx.get('automationTypes')
    require(isinstance(supported,list) and set(AUTOMATIONS.values()) <= set(supported), 'The configured Google API version has not been verified for these optimization settings.')
    # Google requires contains_eu_political_advertising on every new
    # campaign. It is a statement about the ads, so it is the operator's
    # to make; a compiler that filled it in would be making a legal
    # declaration on somebody else's behalf.
    eu = plan.get('euPoliticalAdvertising')
    require(type(eu) is bool, 'Declare whether this campaign contains EU political advertising.')
    campaign = {'resourceName':rn('campaigns',-2),'name':name,'status':'PAUSED','advertisingChannelType':'PERFORMANCE_MAX','campaignBudget':rn('campaignBudgets',-1),'brandGuidelinesEnabled':False,'containsEuPoliticalAdvertising':'CONTAINS_EU_POLITICAL_ADVERTISING' if eu else 'DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING','assetAutomationSettings':[{'assetAutomationType':enum,'assetAutomationStatus':'OPTED_IN' if auto[key] else 'OPTED_OUT'} for key,enum in AUTOMATIONS.items()], **strategy}
    if start > today:
        campaign['startDateTime']=f'{start} 00:00:00'
    if end:
        campaign['endDateTime']=f'{end} 23:59:59'
    merchant = plan.get('merchantId')
    if merchant:
        link = choose(ctx,'merchants',merchant)
        # An id proves a product_link row exists. It does not prove the
        # link was accepted, and a retail campaign built on a pending or
        # denied link compiles clean, approves clean and serves nothing.
        require(link.get('status') == 'ENABLED', 'That Merchant Center link is not active. Accept the link in Merchant Center, refresh, and select it again.')
        campaign['shoppingSetting']={'merchantId':merchant,'feedLabel':text(plan.get('feedLabel'),20,'Feed label')}
    else:
        require(not plan.get('feedLabel'), 'Feed label requires a linked Merchant Center account.')
    ops=[]
    def create(kind, value):
        ops.append({kind+'Operation':{'create':value}})
    budget_fields = {'totalAmountMicros':str(budget),'period':'CUSTOM_PERIOD'} if budget_type=='TOTAL' else {'amountMicros':str(budget),'period':'DAILY'}
    create('campaignBudget',{'resourceName':rn('campaignBudgets',-1),'name':name+' budget','deliveryMethod':'STANDARD','explicitlyShared':False, **budget_fields})
    create('campaign',campaign)
    # Location targeting, the full doc, shared with the Search builder:
    # many positive locations, exclusions, proximity, and the presence
    # choice. See geo_targeting.py. The ids are resolved through choose(),
    # so a browser cannot name a geo constant this account never read.
    geo_spec = {
        'geoTargetType': plan.get('geoTargetType', 'PRESENCE'),
        'locations': plan.get('locations') or [],
        'locationId': plan.get('locationId') or '',
        'excludedLocations': plan.get('excludedLocations') or [],
        'proximities': plan.get('proximities') or [],
    }
    _geo_catalog = (ctx.get('locations') or {}).get('items') or []
    def _resolve_geo(loc_id):
        return geo_targeting.resolve_geo_id(
            loc_id, catalog_items=_geo_catalog, require=require)
    type_setting, geo_ops = geo_targeting.build(
        geo_spec, rn=rn, resolve=_resolve_geo, require=require)
    # All countries and territories is a real, deliberate choice; anything
    # else needs at least one target so nothing ships aimed at the world by
    # omission.
    if not bool(plan.get('allCountries')):
        require(bool(geo_targeting.positive_locations(geo_spec))
                or bool(geo_spec['proximities']),
                'Choose at least one targeted location or radius, or select '
                'All countries and territories.')
    campaign['geoTargetTypeSetting'] = type_setting
    ops.extend(geo_ops)
    language_item = choose(ctx, 'languages', plan.get('languageId'))
    create('campaignCriterion', {'campaign': rn('campaigns', -2),
           'language': {'languageConstant': language_item['resourceName']}})
    # Negative criteria. Performance Max supports KEYWORD and BRAND only as
    # negatives and WEBPAGE negatives are what keep final URL expansion off
    # pages nobody chose (create-campaign-criteria, optimizations pages).
    negatives = plan.get('negativeKeywords', [])
    require(isinstance(negatives, list) and len(negatives) <= NEGATIVE_KEYWORD_MAX, f'Negative keywords: at most {NEGATIVE_KEYWORD_MAX} here. A larger list belongs in a shared negative keyword list in Google Ads.')
    seen_neg = set()
    for entry in negatives:
        require(isinstance(entry, dict) and set(entry) == {'text', 'matchType'}, 'Each negative keyword needs a text and a match type.')
        kw = text(entry.get('text'), 80, 'Negative keyword')
        match = entry.get('matchType')
        require(match in KEYWORD_MATCH, 'Negative keyword match type must be EXACT, PHRASE or BROAD.')
        key = (kw.casefold(), match)
        require(key not in seen_neg, f'Duplicate negative keyword: {kw}.'); seen_neg.add(key)
        create('campaignCriterion',{'campaign':rn('campaigns',-2),'negative':True,'keyword':{'text':kw,'matchType':match}})
    excluded = plan.get('excludedUrls', [])
    require(isinstance(excluded, list) and len(excluded) <= EXCLUDED_URL_MAX, f'Excluded URLs: at most {EXCLUDED_URL_MAX}.')
    seen_url = set()
    for raw in excluded:
        page = text(raw, 2048, 'Excluded URL')
        require(page.casefold() not in seen_url, f'Duplicate excluded URL: {page}.'); seen_url.add(page.casefold())
        create('campaignCriterion',{'campaign':rn('campaigns',-2),'negative':True,'webpage':{'criterionName':('Exclude ' + page)[:2048],'conditions':[{'operand':'URL','argument':page}]}})
    if mode == 'SELECTED_ACTIONS':
        require(all(x['resourceName'].startswith(f'customers/{customer}/') for x in goals), 'Conversion actions must belong to the conversion account.')
        create('customConversionGoal',{'resourceName':rn('customConversionGoals',-4),'name':name+' selected actions','status':'ENABLED','conversionActions':[x['resourceName'] for x in goals]})
        ops.append({'conversionGoalCampaignConfigOperation':{'update':{'resourceName':rn('conversionGoalCampaignConfigs',-2),'goalConfigLevel':'CAMPAIGN','customConversionGoal':rn('customConversionGoals',-4)},'updateMask':'goal_config_level,custom_conversion_goal'}})
        # Disable ALL standard category/origin goals so the exact custom set
        # cannot be widened by inherited primary account goals.
        #
        # THE COVERAGE IS THE CLAIM. With an empty catalog this loop ran
        # zero times, disabled nothing, and the fingerprint still said the
        # campaign used an exact set of actions. The campaign would have
        # inherited every account primary goal instead, which is the one
        # outcome this branch exists to prevent. Every account that tracks
        # conversions has standard goals, so zero of them means the read
        # did not establish coverage rather than that there is none.
        standard = catalog(ctx,'standardGoals')
        require(bool(standard), 'Standard conversion goal coverage is unavailable, so an exact conversion action set cannot be guaranteed. Refresh the account connection and validate again.')
        for goal in standard:
            category=text(goal.get('category'),100,'Goal category'); origin=text(goal.get('origin'),100,'Goal origin')
            require(re.fullmatch(r'[A-Z_]+',category) and re.fullmatch(r'[A-Z_]+',origin),'Invalid standard goal category/origin.')
            ops.append({'campaignConversionGoalOperation':{'update':{'resourceName':rn('campaignConversionGoals',f'-2~{category}~{origin}'),'biddable':False},'updateMask':'biddable'}})
        disabled = len(standard)
    asset_id=-1000
    # ORDER IS A RULE, not a style. structure-requests: "all of the
    # AssetOperations should come before all of the
    # AssetGroupAssetOperations"; the server batches consecutive
    # AssetGroupAssetOperations and checks the minimums at the end of each
    # batch, so an asset create between two links ends a batch early and
    # the whole request fails on a minimum the remaining links would have
    # met. batch-processing adds that an AssetGroup and its
    # AssetGroupAssets must be sequential with nothing between them. So:
    # every new text asset for every group first, then per group: the
    # group, every link, signals, listing filters. The tail of the request
    # (group_ops) is assembled separately and appended after the assets.
    new_assets=[]; group_ops=[]
    for index,g in enumerate(groups):
        group_id=-100-index; group_rn=rn('assetGroups',group_id)
        group_name=text(g.get('name'),128,'Asset group name')
        links=[]
        def link(resource,role):
            links.append({'assetGroupAssetOperation':{'create':{'assetGroup':group_rn,'asset':resource,'fieldType':role}}})
        copy=g.get('copy')
        require(isinstance(copy,dict) and set(copy)==set(TEXT_RULES),f'{group_name}: complete the four text asset types.')
        for role,limits in TEXT_RULES.items():
            values=unique(copy.get(role),*limits,role)
            if role=='DESCRIPTION':
                require(any(len(v)<=SHORT_DESCRIPTION_CHARS for v in values), f'{group_name}: at least one description must be {SHORT_DESCRIPTION_CHARS} characters or fewer (Google: SHORT_DESCRIPTION_REQUIRED).')
            for value in values:
                resource=rn('assets',asset_id);asset_id-=1
                new_assets.append({'assetOperation':{'create':{'resourceName':resource,'textAsset':{'text':value}}}});link(resource,role)
        refs=g.get('assets')
        require(isinstance(refs,list) and len(refs)<=50,f'{group_name}: select at most 50 assets.')
        counts={k:0 for k in (*IMAGE_RULES,'YOUTUBE_VIDEO')}; seen=set()
        for ref in refs:
            require(isinstance(ref,dict) and set(ref)=={'id','role'}, 'Asset selection must contain only an ID and role.')
            role=ref.get('role');require(role in counts,'Unsupported asset role.')
            key=(ref.get('id'),role);require(key not in seen,'Remove duplicate asset/role links.');seen.add(key)
            asset=choose(ctx,'assets',ref.get('id'))
            require(asset.get('customerId')==customer and asset.get('clientSlug')==ctx['clientSlug'],'Asset belongs to a different client/account.')
            resource=asset.get('resourceName','')
            require(re.fullmatch(rf'customers/{customer}/assets/\d+',resource),'Upload this creative to Google Ads and refresh the asset library before validating.')
            if role in IMAGE_RULES:
                w,h,ratio,_,_=IMAGE_RULES[role]
                require(asset.get('type')=='IMAGE' and isinstance(asset.get('width'),int) and isinstance(asset.get('height'),int) and asset['width']>=w and asset['height']>=h and abs(asset['width']/asset['height']-ratio)<=.025,'Image dimensions are missing or unsuitable for this role. Crop it in the existing uploader.')
            else:
                require(asset.get('type')=='YOUTUBE_VIDEO','Select a Google Ads YouTube video asset.')
            counts[role]+=1;link(resource,role)
        for role,(_,_,_,minimum,maximum) in IMAGE_RULES.items():
            require(minimum<=counts[role]<=maximum,f'{group_name}: {role} requires {minimum}–{maximum} assets.')
        require(counts['YOUTUBE_VIDEO']<=VIDEO_MAX,f'Use at most {VIDEO_MAX} videos per asset group.')
        images_total=counts['MARKETING_IMAGE']+counts['SQUARE_MARKETING_IMAGE']+counts['PORTRAIT_MARKETING_IMAGE']
        require(images_total<=IMAGE_TOTAL_MAX,f'{group_name}: {images_total} images across landscape, square and portrait; Google allows {IMAGE_TOTAL_MAX} per asset group.')
        def gcreate(kind, value):
            group_ops.append({kind+'Operation':{'create':value}})
        gcreate('assetGroup',{'resourceName':group_rn,'campaign':rn('campaigns',-2),'name':group_name,'finalUrls':[url(g.get('finalUrl'))],'status':'PAUSED'})
        group_ops.extend(links)
        for theme in unique(g.get('searchThemes',[]),0,THEME_MAX,THEME_CHARS,'Search themes'):
            gcreate('assetGroupSignal',{'assetGroup':group_rn,'searchTheme':{'text':theme}})
        for audience_id in unique(g.get('audienceIds',[]),0,1,128,'Audience signals'):
            audience=choose(ctx,'audiences',audience_id)
            resource=audience.get('resourceName','')
            require(re.fullmatch(rf'customers/{customer}/audiences/\d+',resource),'Audience belongs to another account.')
            require(audience.get('scope')=='CUSTOMER','Choose a reusable customer-scoped audience; an existing group-scoped audience cannot be moved to a new group.')
            gcreate('assetGroupSignal',{'assetGroup':group_rn,'audience':{'audience':resource}})
        products=g.get('products')
        if merchant:
            require(isinstance(products,dict) and products.get('mode') in ('ALL','ITEM_IDS'),'Choose products for every retail asset group.')
            root=rn('assetGroupListingGroupFilters',f'{group_id}~-1')
            base={'assetGroup':group_rn,'listingSource':'SHOPPING'}
            if products['mode']=='ALL':
                require(products.get('confirmedAll') is True,'Confirm inclusion of all products.')
                gcreate('assetGroupListingGroupFilter',{**base,'resourceName':root,'type':'UNIT_INCLUDED'})
            else:
                # listing-groups: a subdivision must be completely
                # partitioned, so it carries an Other node (the empty
                # dimension) in the same request, and every sibling uses
                # the same dimension. Item IDs in, everything else out.
                ids=unique(products.get('itemIds'),1,500,50,'Product item IDs')
                gcreate('assetGroupListingGroupFilter',{**base,'resourceName':root,'type':'SUBDIVISION'})
                for n,item in enumerate(ids,2):
                    gcreate('assetGroupListingGroupFilter',{**base,'resourceName':rn('assetGroupListingGroupFilters',f'{group_id}~-{n}'),'type':'UNIT_INCLUDED','parentListingGroupFilter':root,'caseValue':{'productItemId':{'value':item}}})
                gcreate('assetGroupListingGroupFilter',{**base,'type':'UNIT_EXCLUDED','parentListingGroupFilter':root,'caseValue':{'productItemId':{}}})
        else:
            require(products is None,'Products require a linked Merchant Center account.')
    ops.extend(new_assets); ops.extend(group_ops)
    require(len(ops)<=1000,'Campaign exceeds the 1,000 operation request budget. Reduce groups or product partitions.')
    # A FINGERPRINT, not a receipt. In this codebase a receipt is evidence
    # of a completed write; this is what was approved, hashed, so the
    # publish path can refuse to send anything else.
    require(bool(ctx.get('apiVersion')), 'The Google Ads API version is not configured, so an approval cannot be bound to one.')
    fingerprint={'customerId':customer,'currency':ctx['currency'],
                 'budgetType':budget_type,'budgetMicros':str(budget),'goalMode':mode,
                 'conversionActions':[g['resourceName'] for g in goals],
                 # Whether any operation actually PINS those actions. In
                 # account default mode nothing does: the campaign follows
                 # whatever is primary at serve time, which can change
                 # after approval, so no screen may render that list as a
                 # guarantee.
                 'conversionActionsPinned': mode == 'SELECTED_ACTIONS',
                 'standardGoalsDisabled': disabled,
                 'merchantId': merchant or None,
                 'euPoliticalAdvertising': eu,
                 'geoTargetType': geo_spec['geoTargetType'],
                 'locations': sorted(geo_targeting.positive_locations(geo_spec)),
                 'excludedLocations': sorted(geo_spec['excludedLocations']),
                 'proximities': len(geo_spec['proximities']),
                 'negativeKeywords': len(negatives), 'excludedUrls': len(excluded),
                 'assetGroupCount':len(groups),'operationCount':len(ops),
                 'lifecycleMode': lifecycle_mode,
                 'newCustomerValueMicros': str(new_customer_value) if new_customer_value is not None else None,
                 'contextRevision':ctx['contextRevision'],
                 'apiVersion':ctx['apiVersion'],'status':'PAUSED'}
    fingerprint['operationsSha256']=hashlib.sha256(json.dumps(ops,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'mutateOperations':ops,'partialFailure':False,
            'fingerprint':fingerprint,
            'lifecycle': ({'mode': lifecycle_mode, 'valueMicros': new_customer_value}
                          if lifecycle_mode != 'STANDARD' else None)}
