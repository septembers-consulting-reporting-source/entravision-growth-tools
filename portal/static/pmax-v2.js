/* Entravision growth tools · Performance Max campaign builder, schema version 2.

   The compiler in portal/pmax_plan.py is the contract. Everything this file
   emits is the allowlist in compile_plan() and nothing else: the browser
   supplies opaque catalog ids, roles and copy, and the server resolves every
   resource name itself. Anything this page "knows" about an asset's size, a
   merchant link's state or a conversion action's value verification came from
   a server catalog in the mount payload, never from the form.

   Three rules this file exists to keep:

   1. A catalog whose state is not "complete" is UNAVAILABLE, not empty. An
      account that owns no audiences and an audience read that failed are
      different facts, and rendering the same empty picker for both is how
      somebody concludes the account has nothing and moves on.
   2. NOTHING is stored in the browser. localStorage/sessionStorage would put
      a campaign plan in a place no audit trail can see and no other device
      can reach; drafts go to {base}/draft and come back in the mount payload.
   3. The local pre-checks in here mirror the compiler so the operator sees a
      problem while they can still fix it. They are NOT a verdict. Only the
      server says a plan compiles, and only Google says Google accepts it, so
      the review step reports those two separately and never merges them into
      one word like "ready". */
(function (global) {
  'use strict';

  // Round 563/565: a lost create's check page, only in that page's own shape.
  const lostLink = u => (typeof u === 'string' && /^\/c\/[A-Za-z0-9_-]+\/lost\/[A-Za-z0-9_]{4,120}$/.test(u)) ? u : '';
  const esc = x => String(x ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const uid = () => (crypto.randomUUID ? crypto.randomUUID() : 'g' + Math.random().toString(36).slice(2));
  const glyphs = value => [...String(value ?? '').trim()].length;
  const fold = value => String(value ?? '').trim().toLowerCase();
  const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

  // Mirrors TEXT_RULES / IMAGE_RULES in pmax_plan.py. Kept as data so the
  // counters, the min/max captions and the local checks cannot drift apart
  // from each other -- only from the compiler, which is the one thing a
  // reviewer has to diff.
  const TEXT_RULES = {
    HEADLINE:      {min: 3, max: 15, chars: 30, label: 'Headlines', one: 'Headline'},
    LONG_HEADLINE: {min: 1, max: 5,  chars: 90, label: 'Long headlines', one: 'Long headline'},
    DESCRIPTION:   {min: 2, max: 5,  chars: 90, label: 'Descriptions', one: 'Description'},
    BUSINESS_NAME: {min: 1, max: 1,  chars: 25, label: 'Business name', one: 'Business name'}
  };
  const TEXT_ORDER = ['HEADLINE', 'LONG_HEADLINE', 'DESCRIPTION', 'BUSINESS_NAME'];
  const IMAGE_TOTAL_MAX = 20; // mirrors IMAGE_TOTAL_MAX in pmax_plan.py
  // Round 36: the full asset requirements table for a campaign with brand
  // guidelines OFF (the only configuration the compiler emits). Portrait
  // images and landscape logos are optional roles Google accepts; the
  // three required ones stay required.
  const IMAGE_RULES = {
    MARKETING_IMAGE:          {w: 600, h: 314, ratio: 1.91, min: 1, max: 20, label: 'Landscape image', shape: '1.91:1'},
    SQUARE_MARKETING_IMAGE:   {w: 300, h: 300, ratio: 1,    min: 1, max: 20, label: 'Square image',    shape: '1:1'},
    PORTRAIT_MARKETING_IMAGE: {w: 480, h: 600, ratio: 0.8,  min: 0, max: 20, label: 'Portrait image',  shape: '4:5'},
    LOGO:                     {w: 128, h: 128, ratio: 1,    min: 1, max: 5,  label: 'Logo',            shape: '1:1'},
    LANDSCAPE_LOGO:           {w: 512, h: 128, ratio: 4,    min: 0, max: 20, label: 'Landscape logo',  shape: '4:1'}
  };
  const IMAGE_ORDER = ['MARKETING_IMAGE', 'SQUARE_MARKETING_IMAGE', 'PORTRAIT_MARKETING_IMAGE', 'LOGO', 'LANDSCAPE_LOGO'];
  const VIDEO_MAX = 15;
  const SHORT_DESCRIPTION_CHARS = 60;
  const NEGATIVE_KEYWORD_MAX = 500, EXCLUDED_URL_MAX = 100;
  const RATIO_TOLERANCE = 0.025;       // the compiler's tolerance, to the digit
  const THEME_MAX = 25, THEME_CHARS = 80, ITEM_MAX = 500, ITEM_CHARS = 50;
  const GROUP_MAX = 100, ASSETS_PER_GROUP = 50;

  const AUTOMATION_FIELDS = [
    ['finalUrlExpansion', 'Final URL expansion',
     'Google may send traffic to pages on your site that nobody chose here, including pages you would not have advertised. Leave this off unless someone has reviewed which pages can receive paid traffic.'],
    ['textCustomization', 'Text asset automation',
     'Google may rewrite and generate headlines and descriptions from your site and your existing copy.'],
    ['imageEnhancement', 'Image enhancement',
     'Google may crop and enhance the images you supplied to fill formats you did not provide.'],
    ['landingPageImages', 'Images from your landing page',
     'Google may extract images from the landing page and run them as assets.'],
    ['videoEnhancement', 'Enhanced YouTube videos',
     'Google may generate additional video variants from the videos you supplied.']
  ];
  const BIDDING_CHOICES = [
    ['MAXIMIZE_CONVERSIONS', 'Maximize conversions', 'Spend the budget on as many conversions as it can get. No target.'],
    ['TARGET_CPA', 'Target CPA', 'Maximize conversions toward a cost per conversion you set.'],
    ['MAXIMIZE_CONVERSION_VALUE', 'Maximize conversion value', 'Spend the budget on as much conversion value as it can get. Needs verified values.'],
    ['TARGET_ROAS', 'Target ROAS', 'Maximize conversion value toward a return you set. Needs verified values.']
  ];
  const VALUE_BIDDING = ['MAXIMIZE_CONVERSION_VALUE', 'TARGET_ROAS'];
  const STEPS = ['Campaign', 'Goals', 'Asset groups', 'Review'];

  /* Money is parsed the way pmax_plan.amount() parses it, in BigInt, so the
     ceiling comparison on screen is the same comparison the compiler makes.
     Float micros would disagree with the server at the cent. */
  function toMicros(value) {
    const m = /^(\d{1,12})(?:\.(\d{1,6}))?$/.exec(String(value ?? '').trim());
    if (!m) return null;
    const n = BigInt(m[1]) * 1000000n + BigInt((m[2] || '').padEnd(6, '0'));
    return (n > 0n && n <= 9223372036854775807n) ? n : null;
  }
  const microsToUnits = micros => Number(micros) / 1e6;

  function api(baseUrl, csrf) {
    const base = new URL(baseUrl, location.href);
    if (base.origin !== location.origin) throw new Error('The campaign API must be same origin.');
    const root = base.href.replace(/\/$/, '');
    async function request(path, options = {}) { return send(root + path, options); }
    // A sibling door: same origin, same credentials, same CSRF, addressed
    // absolutely instead of under this builder's own base.
    async function at(path, options = {}) {
      if (String(path).charAt(0) !== '/') throw new Error('A September path must be absolute.');
      return send(path, options);
    }
    const READ_LOST = 'This could not be read just now. Try again in a minute.';
    const WRITE_LOST = 'The answer could not be read. Reload the page to check before you try again.';
    async function send(url, options = {}) {
      let response;
      try {
        response = await fetch(url, {credentials: 'same-origin', ...options,
          headers: {'X-CSRF-Token': csrf, ...(options.headers || {})}});
      } catch (e) {
        // A named cause, never a silent empty state: "nothing happened" and
        // "the request never left the browser" look identical otherwise.
        throw new Error('The request did not reach September (' + (e.message || 'connection failed') + ').');
      }
      // Round 926: an answer that is not JSON (a server error page, or the sign in page after a
      // session ended) says a plain sentence, never "September returned HTTP 500." A write never
      // claims it did not land.
      let body = null, unread = false;
      if (response.status !== 204) {
        try { body = await response.json(); } catch (e) { if (e && e.name === 'AbortError') throw e; unread = true; }
      }
      if (unread) {
        const write = String(options.method || 'GET').toUpperCase() !== 'GET';
        throw Object.assign(new Error(write ? WRITE_LOST : READ_LOST), {unread: true});
      }
      if (!response.ok) {
        const err = new Error((body && (body.error || body.message)) || ('September returned HTTP ' + response.status + '.'));
        // Round 563: a create whose answer was lost names the page where a
        // person who checked the account settles it. Only that page's shape.
        if (body) err.lostUrl = lostLink(body.lostUrl);
        throw err;
      }
      if (body === null && response.status !== 204) throw new Error('September returned a response this page could not read (HTTP ' + response.status + ').');
      return body;
    }
    const post = (path, value) => request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(value)});
    // The client root, derived rather than rebuilt: /c/<slug>/pmax becomes
    // /c/<slug>, so a sibling door can be addressed without a second copy of
    // the slug going stale.
    // Round 104: `root` is the absolute href, and at() refuses anything
    // that does not start with '/'. So every sibling door built from the
    // href (the round 64 upload, the copy door) threw "A September path
    // must be absolute" before it reached the network. The DOM suite for
    // this round caught it; the client root is the PATH, as at() expects.
    const clientRoot = base.pathname.replace(/\/$/, '').replace(/\/[^/]+$/, '');
    return {
      context: () => request('/context'),
      saveDraft: (plan, slot) => post('/draft', {plan, slot: slot || ''}),
      validate: plan => post('/validate', {plan}),
      approve: plan => post('/approve', {plan}),
      wrapUserList: userListId => post('/audience-from-list', {userListId}),
      createCustomAudience: (name, members) => post('/custom-audience', {name, members}),
      createConversionAction: payload => post('/conversion-action', payload),
      // Round 104: one copy door for every builder, addressed at the client root.
      generateCopy: body => at(clientRoot + '/copy/generate', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
      // Round 64. Both doors are siblings of this builder, not children of
      // it: the base here is /c/<slug>/pmax, while the library upload lives
      // under /c/<slug>/studio and the push under /c/<slug>/creative. The
      // client root is derived from the base rather than rebuilt from the
      // slug, so a change to one cannot silently leave the others behind.
      //
      // Multipart on purpose: the body carries file bytes and the browser
      // must set its own boundary, so no Content-Type is passed here.
      // The role sent is the library's own filing label. It does not
      // constrain the Google asset, which carries no role until a campaign
      // links it, so an unknown role files as a marketing image rather
      // than failing the upload.
      uploadImage: (file, role) => {
        const form = new FormData();
        form.append('file', file);
        form.append('role', role === 'LOGO' || role === 'SQUARE_MARKETING_IMAGE' ? role : 'MARKETING_IMAGE');
        return at(clientRoot + '/studio/media', {method: 'POST', body: form});
      },
      pushImageToGoogle: assetId => at(
        clientRoot + '/creative/push/' + encodeURIComponent(assetId) + '/gads',
        {method: 'POST'}),
      publish: token => post('/publish', {token})
    };
  }

  function mount(root, payload) {
    const service = api(payload.base, payload.csrf);
    const AP = global.SeptemberAssetPicker;
    const GEO = global.SeptemberGeoPicker;
    let ctx = payload.context || {};
    let step = 0, activeKey = null, busy = false, statusText = '', statusError = false, statusLink = '';
    let validation = null, approval = null, published = null;
    let assetQuery = '', picker = null;   // picker holds the open role's popup
    let caName = '', caKeywords = '', caUrls = '';
    let cvOpen = false, cvMsg = '', cvOk = false;
    let cvForm = {name: '', type: 'WEBPAGE', category: 'DEFAULT', countingType: 'ONE_PER_CLICK', defaultValue: '', alwaysUseDefault: false, viewThroughDays: '30'};
    const CV_TYPES = [['WEBPAGE', 'Website (tag on the site)'], ['WEBSITE_CALL', 'Calls from a website number'], ['CLICK_TO_CALL', 'Calls from a call ad or asset'], ['UPLOAD_CLICKS', 'Offline / CRM import (by click)'], ['UPLOAD_CALLS', 'Offline import (by call)']];
    const CV_CATEGORIES = ['DEFAULT', 'PURCHASE', 'LEAD', 'SUBMIT_LEAD_FORM', 'QUALIFIED_LEAD', 'CONVERTED_LEAD', 'BOOK_APPOINTMENT', 'REQUEST_QUOTE', 'SIGNUP', 'CONTACT', 'PHONE_CALL_LEAD', 'ADD_TO_CART', 'BEGIN_CHECKOUT', 'SUBSCRIBE_PAID', 'PAGE_VIEW', 'DOWNLOAD', 'GET_DIRECTIONS', 'OUTBOUND_CLICK', 'ENGAGEMENT', 'OTHER'];
    const cvReset = () => { cvForm = {name: '', type: 'WEBPAGE', category: 'DEFAULT', countingType: 'ONE_PER_CLICK', defaultValue: '', alwaysUseDefault: false, viewThroughDays: '30'}; cvOk = false; cvMsg = ''; };
    // Location panel transient state (chosen ids live in the draft).
    let geoQuery = '', geoResults = [], geoLoading = false, geoError = '';
    let geoOptionsOpen = false, geoMode = 'location', geoModalOpen = false, geoSeq = 0, geoTimer = null;
    // 2026-09-16 (Jefe): "Enter another location" could not be selected.
    // geoPreset() DERIVES the preset from the draft, and every named preset
    // is a specific set of locations, so CUSTOM was only ever derived when a
    // custom location was already in the draft. Choosing it set no location,
    // the derivation fell back to whatever the draft already was, and the
    // radio snapped back. You could not get in, because getting in required
    // already being there. This flag is the way in. It is interface state and
    // not part of the plan, like geoModalOpen beside it, so nothing new is
    // sent to the compiler and no existing targeting is discarded to reach it.
    let geoCustom = false;
    let saveTimer = null, saveTail = Promise.resolve(), saveState = '';

    const blankGroup = () => ({
      key: uid(), name: '', finalUrl: '',
      copy: {HEADLINE: ['', '', ''], LONG_HEADLINE: [''], DESCRIPTION: ['', ''], BUSINESS_NAME: ['']},
      assets: [], themes: [''], audienceId: '',
      productMode: 'ALL', confirmedAll: false, itemIdsText: ''
    });

    /* The start date defaults to the ACCOUNT's today, from the server, and
       never to new Date(). The browser clock is in the operator's time zone,
       not the Google Ads account's, so a builder in Los Angeles at 5pm was
       proposing yesterday to an account in Sydney and the compiler rejected
       it as a past start date. If the server did not send accountToday the
       field starts empty and says so; it does not get a guess. */
    const blankDraft = () => ({
      name: '', budgetType: 'DAILY', dailyBudget: '', startDate: ctx.accountToday || '', endDate: '',
      locationId: '', languageId: '', bidding: 'MAXIMIZE_CONVERSIONS',
      locations: [], excludedLocations: [], geoTargetType: 'PRESENCE_OR_INTEREST', proximities: [],
      allCountries: false, geoDisplay: {},
      targetCpa: '', targetRoasPercent: '',
      lifecycleMode: 'STANDARD', newCustomerValue: '',   // Round 104: customer acquisition
      goalMode: 'ACCOUNT_DEFAULT', conversionActionIds: [],
      automation: {finalUrlExpansion: false, textCustomization: false, imageEnhancement: false, landingPageImages: false, videoEnhancement: false},
      merchantId: '', feedLabel: '',
      euPoliticalAdvertising: '',            // '' until the operator declares; 'yes' | 'no'
      negativeKeywordsText: '', negativeMatch: 'PHRASE', excludedUrlsText: '',
      groups: [blankGroup()]
    });
    const linesOf = text => String(text || '').split('\n').map(x => x.trim()).filter(Boolean);

    let draft = blankDraft();

    /* ---- catalogs ---------------------------------------------------- */

    function cat(name) {
      const value = ctx[name];
      if (value && typeof value === 'object') return value;
      return {state: 'unavailable', items: [], error: 'The account context did not include this catalog.'};
    }
    const complete = name => cat(name).state === 'complete' && Array.isArray(cat(name).items);
    const items = name => (complete(name) ? cat(name).items : []);
    const find = (name, id) => items(name).filter(x => String(x.id) === String(id))[0] || null;

    function unavailable(name, label) {
      const c = cat(name);
      return `<div class="pmaxv2-unavail" role="group" aria-label="${esc(label)} unavailable">
        <strong>${esc(label)} could not be read from this account.</strong>
        <p>${esc(c.error || 'The account connection did not return this catalog.')}</p>
        <p class="pmaxv2-muted">No picker is shown, because an empty list here would claim the account owns nothing and that is not what happened.</p>
        ${btn('Retry this account read', 'retry-context')}
      </div>`;
    }

    /* ---- helpers ----------------------------------------------------- */

    function money(units) {
      const code = ctx.currency || ctx.accountCurrency || '';
      try { return new Intl.NumberFormat(undefined, {style: 'currency', currency: code}).format(units); }
      catch (e) { return units.toFixed(2) + (code ? ' ' + code : ''); }
    }
    function btn(label, action, opts) {
      const o = opts || {};
      return `<button type="button" class="pmaxv2-btn${o.primary ? ' pmaxv2-primary' : ''}${o.danger ? ' pmaxv2-danger' : ''}${o.cls ? ' ' + o.cls : ''}" data-pm="${esc(action)}"${o.disabled ? ' disabled' : ''}${o.extra ? ' ' + o.extra : ''}>${esc(label)}</button>`;
    }
    const cleanList = list => (Array.isArray(list) ? list : []).map(x => String(x ?? '').trim()).filter(Boolean);
    const groupOf = key => draft.groups.filter(g => g.key === key)[0] || null;
    const active = () => groupOf(activeKey) || draft.groups[0] || null;
    const itemIdsOf = g => String(g.itemIdsText || '').split('\n').map(x => x.trim()).filter(Boolean);

    /* A role an asset cannot legally take, and WHY, in the compiler's own
       terms. The dimension checks are Google's reported pixels; a null width
       is refused rather than assumed, because the compiler refuses it too and
       "we could not read the size" is not "the size is fine". */
    function roleProblem(asset, role) {
      if (!asset) return 'This asset is no longer in the account asset library.';
      if (role === 'YOUTUBE_VIDEO') return asset.type === 'YOUTUBE_VIDEO' ? '' : 'Only a Google Ads YouTube video asset can be used as a video.';
      if (asset.type !== 'IMAGE') return 'This is not an image asset.';
      const rule = IMAGE_RULES[role];
      if (!rule) return 'Unsupported asset role.';
      if (typeof asset.width !== 'number' || typeof asset.height !== 'number' || !asset.width || !asset.height) {
        return 'Google did not report this image’s dimensions, so it cannot be assigned a role. Re-upload it in the Google Ads asset library.';
      }
      if (asset.width < rule.w || asset.height < rule.h) return `${rule.label} needs at least ${rule.w}×${rule.h}px. This image is ${asset.width}×${asset.height}px.`;
      if (Math.abs(asset.width / asset.height - rule.ratio) > RATIO_TOLERANCE) return `${rule.label} needs a ${rule.shape} crop. This image is ${(asset.width / asset.height).toFixed(2)}:1.`;
      return '';
    }
    const roleCount = (g, role) => g.assets.filter(a => a.role === role).length;
    const hasAsset = (g, id, role) => g.assets.some(a => String(a.id) === String(id) && a.role === role);

    /* Goals the campaign would actually optimise toward, as compile_plan()
       resolves them: the explicit selection, or every account primary. Value
       bidding is judged against this list in both modes. */
    function resolvedGoals() {
      if (!complete('conversionActions')) return [];
      if (draft.goalMode === 'SELECTED_ACTIONS') return draft.conversionActionIds.map(id => find('conversionActions', id)).filter(Boolean);
      return items('conversionActions').filter(a => a.accountPrimary === true);
    }
    const unverifiedGoals = () => resolvedGoals().filter(a => a.valueVerified !== true);
    const valueBidding = () => VALUE_BIDDING.indexOf(draft.bidding) >= 0;

    /* ---- local pre-checks (advisory, never a verdict) ----------------- */

    const issue = (message, at, groupKey) => ({message, step: at, groupKey: groupKey || null});

    function campaignIssues() {
      const out = [];
      if (ctx.accountCurrency && ctx.currency && ctx.accountCurrency !== ctx.currency) {
        out.push(issue('The account currency (' + ctx.accountCurrency + ') differs from this draft’s currency (' + ctx.currency + '). The compiler refuses that; reload the account.', 0));
      }
      if (!draft.name.trim() || glyphs(draft.name) > 128) out.push(issue('Name the campaign, 1–128 characters.', 0));
      const micros = toMicros(draft.dailyBudget);
      if (!micros) out.push(issue('Enter a budget as a positive decimal amount, for example 50.00.', 0));
      if (draft.budgetType === 'TOTAL' && (!ISO_DATE.test(draft.startDate) || !ISO_DATE.test(draft.endDate))) out.push(issue('A total campaign budget needs both a start date and an end date.', 0));
      if (!ISO_DATE.test(draft.startDate)) out.push(issue('Choose a start date.', 0));
      else if (ctx.accountToday && draft.startDate < ctx.accountToday) out.push(issue('Start date is before today in the account time zone (' + ctx.accountToday + (ctx.timezone ? ', ' + ctx.timezone : '') + ').', 0));
      if (draft.endDate && !ISO_DATE.test(draft.endDate)) out.push(issue('The end date is not a valid date.', 0));
      else if (draft.endDate && ISO_DATE.test(draft.startDate) && draft.endDate < draft.startDate) out.push(issue('The end date is before the start date.', 0));
      if (!complete('locations')) out.push(issue('Locations could not be read, so no location can be targeted.', 0));
      else if (!draft.locations.length && !draft.proximities.length) out.push(issue('Choose at least one targeted location, or add a proximity radius.', 0));
      else {
        draft.locations.forEach(id => { if (!find('locations', id)) out.push(issue('A targeted location is no longer in this account. Refresh the account data.', 0)); });
        draft.excludedLocations.forEach(id => { if (!find('locations', id)) out.push(issue('An excluded location is no longer in this account.', 0)); });
        if (draft.locations.some(id => draft.excludedLocations.includes(id))) out.push(issue('A location is both targeted and excluded.', 0));
        draft.proximities.forEach((p, i) => {
          const cap = p.unit === 'KILOMETERS' ? 800 : 500;
          if (!(Number(p.radius) > 0 && Number(p.radius) <= cap)) out.push(issue('Proximity ' + (i + 1) + ' needs a radius of 1 to ' + cap + '.', 0));
          if (!(Number(p.lat) >= -90 && Number(p.lat) <= 90) || !(Number(p.lon) >= -180 && Number(p.lon) <= 180)) out.push(issue('Proximity ' + (i + 1) + ' needs a valid latitude and longitude.', 0));
        });
      }
      if (!complete('languages')) out.push(issue('Languages could not be read, so no language can be targeted.', 0));
      else if (!find('languages', draft.languageId)) out.push(issue('Choose the campaign language.', 0));
      if (draft.bidding === 'TARGET_CPA' && !toMicros(draft.targetCpa)) out.push(issue('Enter a target CPA as a positive decimal amount.', 0));
      if (draft.lifecycleMode !== 'STANDARD' && !toMicros(draft.newCustomerValue)) out.push(issue('Enter the new customer value as a positive decimal amount; Google requires it on the acquisition goal.', 0));
      if (draft.bidding === 'TARGET_ROAS') {
        const percent = Number(draft.targetRoasPercent);
        if (!/^\d{1,12}(\.\d{1,6})?$/.test(String(draft.targetRoasPercent).trim()) || !(percent > 0)) out.push(issue('Enter a target ROAS as a positive percentage, for example 400 for 4×.', 0));
      }
      if (draft.merchantId) {
        const link = find('merchants', draft.merchantId);
        if (!link) out.push(issue('The selected Merchant Center link is no longer in this account. Refresh and select it again.', 0));
        else if (link.status !== 'ENABLED') out.push(issue('Merchant Center link ' + link.id + ' is ' + (link.status || 'not active') + '. Accept the link in Merchant Center, then refresh.', 0));
        if (!draft.feedLabel.trim() || glyphs(draft.feedLabel) > 20) out.push(issue('Enter the feed label for the Merchant Center account, 1–20 characters.', 0));
      }
      if (draft.euPoliticalAdvertising !== 'yes' && draft.euPoliticalAdvertising !== 'no') out.push(issue('Declare whether this campaign contains EU political advertising. Google requires the declaration on every new campaign and it is yours to make, not the builder’s.', 0));
      const negatives = linesOf(draft.negativeKeywordsText);
      if (negatives.length > NEGATIVE_KEYWORD_MAX) out.push(issue('At most ' + NEGATIVE_KEYWORD_MAX + ' negative keywords here (there are ' + negatives.length + '). A larger list belongs in a shared negative keyword list in Google Ads.', 0));
      negatives.filter(t => glyphs(t) > 80).forEach(t => out.push(issue('Negative keyword over 80 characters: "' + t.slice(0, 40) + '".', 0)));
      if (new Set(negatives.map(fold)).size !== negatives.length) out.push(issue('Negative keywords: remove duplicates.', 0));
      const excluded = linesOf(draft.excludedUrlsText);
      if (excluded.length > EXCLUDED_URL_MAX) out.push(issue('At most ' + EXCLUDED_URL_MAX + ' excluded URLs (there are ' + excluded.length + ').', 0));
      if (new Set(excluded.map(fold)).size !== excluded.length) out.push(issue('Excluded URLs: remove duplicates.', 0));
      return out;
    }

    function goalIssues() {
      const out = [];
      if (ctx.conversionCustomerId && ctx.customerId && ctx.conversionCustomerId !== ctx.customerId) {
        out.push(issue('Conversion tracking lives in account ' + ctx.conversionCustomerId + ', not ' + ctx.customerId + '. This builder cannot create a custom goal in another account. Configure one in the conversion account first.', 1));
      }
      const supported = Array.isArray(ctx.automationTypes) ? ctx.automationTypes : [];
      const needed = ['FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION', 'TEXT_ASSET_AUTOMATION', 'GENERATE_IMAGE_ENHANCEMENT', 'GENERATE_IMAGE_EXTRACTION', 'GENERATE_ENHANCED_YOUTUBE_VIDEOS'];
      const missing = needed.filter(x => supported.indexOf(x) < 0);
      if (missing.length) out.push(issue('The configured Google API version has not been verified for these asset optimization settings: ' + missing.join(', ') + '.', 1));
      if (!complete('conversionActions')) { out.push(issue('Conversion actions could not be read, so no goal decision can be made.', 1)); return out; }
      if (draft.goalMode === 'SELECTED_ACTIONS') {
        const chosen = resolvedGoals();
        if (!draft.conversionActionIds.length) out.push(issue('Choose at least one conversion action, or switch to the account’s primary goals.', 1));
        if (draft.conversionActionIds.length > 100) out.push(issue('Choose at most 100 conversion actions.', 1));
        if (chosen.length !== draft.conversionActionIds.length) out.push(issue('A selected conversion action is no longer in the account. Refresh and select again.', 1));
        chosen.filter(a => a.enabled !== true).forEach(a => out.push(issue('Conversion action "' + a.name + '" is disabled in Google Ads and cannot be used as a goal.', 1)));
        // The compiler disables every standard goal in this mode so the exact
        // set cannot widen, and it refuses when that coverage is unproven.
        if (!complete('standardGoals') || !items('standardGoals').length) {
          out.push(issue('Standard conversion goal coverage is unavailable, so an exact conversion action set cannot be guaranteed. Refresh the account connection before validating.', 1));
        }
      } else {
        if (!resolvedGoals().length) out.push(issue('This account returned no primary conversion actions, so there is no account default to follow. Refresh conversion settings or select actions explicitly.', 1));
      }
      if (valueBidding()) {
        unverifiedGoals().forEach(a => out.push(issue('"' + a.name + '" has no verified conversion values, and value bidding needs every goal to have them.', 1)));
      }
      return out;
    }

    function groupIssues(g) {
      const out = [], at = 2, k = g.key;
      if (!g.name.trim() || glyphs(g.name) > 128) out.push(issue('Name this asset group, 1–128 characters.', at, k));
      const url = g.finalUrl.trim();
      if (!url) out.push(issue('Enter the final URL for this asset group.', at, k));
      else if (glyphs(url) > 2048) out.push(issue('The final URL is longer than 2,048 characters.', at, k));
      else {
        let parsed = null;
        try { parsed = new URL(url); } catch (e) { parsed = null; }
        if (!parsed || parsed.protocol !== 'https:' || !parsed.hostname || parsed.username || parsed.password) {
          out.push(issue('Use an HTTPS final URL with no username or password in it.', at, k));
        }
      }
      TEXT_ORDER.forEach(role => {
        const rule = TEXT_RULES[role], values = cleanList(g.copy[role]);
        if (values.length < rule.min || values.length > rule.max) out.push(issue(rule.label + ': provide ' + rule.min + '–' + rule.max + ' entries.', at, k));
        values.filter(v => glyphs(v) > rule.chars).forEach(v => out.push(issue(rule.one + ' over ' + rule.chars + ' characters: "' + v.slice(0, 40) + '".', at, k)));
        if (new Set(values.map(fold)).size !== values.length) out.push(issue(rule.label + ': remove duplicate entries.', at, k));
        if (role === 'DESCRIPTION' && values.length && !values.some(v => glyphs(v) <= SHORT_DESCRIPTION_CHARS)) out.push(issue('At least one description must be ' + SHORT_DESCRIPTION_CHARS + ' characters or fewer (Google: SHORT_DESCRIPTION_REQUIRED).', at, k));
      });
      if (g.assets.length > ASSETS_PER_GROUP) out.push(issue('Select at most ' + ASSETS_PER_GROUP + ' assets in one group.', at, k));
      if (complete('assets')) {
        IMAGE_ORDER.forEach(role => {
          const rule = IMAGE_RULES[role], n = roleCount(g, role);
          if (n < rule.min) out.push(issue(rule.label + ': add ' + rule.min + '–' + rule.max + '.', at, k));
          else if (n > rule.max) out.push(issue(rule.label + ': at most ' + rule.max + ' (there are ' + n + ').', at, k));
        });
        if (roleCount(g, 'YOUTUBE_VIDEO') > VIDEO_MAX) out.push(issue('Use at most ' + VIDEO_MAX + ' videos in one asset group.', at, k));
        const imagesTotal = roleCount(g, 'MARKETING_IMAGE') + roleCount(g, 'SQUARE_MARKETING_IMAGE') + roleCount(g, 'PORTRAIT_MARKETING_IMAGE');
        if (imagesTotal > IMAGE_TOTAL_MAX) out.push(issue('Google allows ' + IMAGE_TOTAL_MAX + ' images per asset group across landscape, square and portrait (there are ' + imagesTotal + ').', at, k));
        g.assets.forEach(ref => {
          const problem = roleProblem(find('assets', ref.id), ref.role);
          if (problem) out.push(issue(problem, at, k));
        });
      } else {
        out.push(issue('The asset library could not be read, so no creative can be attached to this group.', at, k));
      }
      const themes = cleanList(g.themes);
      if (themes.length > THEME_MAX) out.push(issue('Use at most ' + THEME_MAX + ' search themes.', at, k));
      themes.filter(t => glyphs(t) > THEME_CHARS).forEach(t => out.push(issue('Search theme over ' + THEME_CHARS + ' characters: "' + t.slice(0, 40) + '".', at, k)));
      if (new Set(themes.map(fold)).size !== themes.length) out.push(issue('Search themes: remove duplicates.', at, k));
      if (g.audienceId) {
        const audience = find('audiences', g.audienceId);
        if (!audience) out.push(issue('The selected audience signal is no longer in this account.', at, k));
        else if (audience.scope !== 'CUSTOMER') out.push(issue('"' + audience.name + '" is not a reusable customer-scoped audience and cannot be attached to a new group.', at, k));
      }
      if (draft.merchantId) {
        if (g.productMode === 'ALL' && !g.confirmedAll) out.push(issue('Confirm that this group should advertise every product in the feed.', at, k));
        if (g.productMode === 'ITEM_IDS') {
          const ids = itemIdsOf(g);
          if (!ids.length || ids.length > ITEM_MAX) out.push(issue('List 1–' + ITEM_MAX + ' product item IDs, one per line.', at, k));
          ids.filter(x => glyphs(x) > ITEM_CHARS).forEach(x => out.push(issue('Product item ID over ' + ITEM_CHARS + ' characters: "' + x.slice(0, 40) + '".', at, k)));
          if (new Set(ids.map(fold)).size !== ids.length) out.push(issue('Product item IDs: remove duplicates.', at, k));
        }
      }
      return out;
    }

    function groupsIssues() {
      const out = [];
      if (!draft.groups.length || draft.groups.length > GROUP_MAX) out.push(issue('Build 1–' + GROUP_MAX + ' asset groups.', 2));
      const names = draft.groups.map(g => fold(g.name));
      if (new Set(names).size !== names.length) out.push(issue('Asset group names must be unique, ignoring case and surrounding spaces.', 2));
      draft.groups.forEach(g => out.push(...groupIssues(g)));
      return out;
    }

    function localIssues() { return [...campaignIssues(), ...goalIssues(), ...groupsIssues()]; }
    const stepIssues = i => localIssues().filter(x => x.step === i);

    /* ---- the plan object --------------------------------------------- */

    /* Exactly the allowlist in compile_plan(). Keys outside it make the
       compiler refuse the whole plan, and an inactive bid target left in the
       object is refused by name, so the unused target is never sent. */
    function buildPlan() {
      const plan = {
        schemaVersion: 2,
        clientSlug: ctx.clientSlug, customerId: ctx.customerId,
        currency: ctx.currency, contextRevision: ctx.contextRevision,
        name: draft.name.trim(), status: 'PAUSED',
        budgetType: draft.budgetType === 'TOTAL' ? 'TOTAL' : 'DAILY',
        dailyBudget: String(draft.dailyBudget || '').trim(),
        startDate: draft.startDate, endDate: draft.endDate || '',
        bidding: draft.bidding,
        goalMode: draft.goalMode,
        conversionActionIds: draft.goalMode === 'SELECTED_ACTIONS' ? draft.conversionActionIds.slice() : [],
        automation: {
          finalUrlExpansion: !!draft.automation.finalUrlExpansion,
          textCustomization: !!draft.automation.textCustomization,
          imageEnhancement: !!draft.automation.imageEnhancement,
          landingPageImages: !!draft.automation.landingPageImages,
          videoEnhancement: !!draft.automation.videoEnhancement
        },
        languageId: draft.languageId,
        geoTargetType: draft.geoTargetType,
        allCountries: !!draft.allCountries,
        locations: draft.locations.slice(),
        excludedLocations: draft.excludedLocations.slice(),
        proximities: draft.proximities.map(p => p.place
          ? ({radius: Number(p.radius), unit: p.unit, place: p.place, countryCode: p.countryCode || 'US'})
          : ({radius: Number(p.radius), unit: p.unit, lat: Number(p.lat), lon: Number(p.lon), label: p.label || ''})),
        lifecycleMode: draft.lifecycleMode || 'STANDARD',
        ...(draft.lifecycleMode && draft.lifecycleMode !== 'STANDARD' ? {newCustomerValue: String(draft.newCustomerValue || '').trim()} : {}),
        // The declaration travels as a boolean only once it has been made.
        // An undeclared draft sends nothing and the compiler refuses it,
        // which is the honest failure; a default would be a legal
        // statement nobody made.
        ...(draft.euPoliticalAdvertising === 'yes' || draft.euPoliticalAdvertising === 'no' ? {euPoliticalAdvertising: draft.euPoliticalAdvertising === 'yes'} : {}),
        negativeKeywords: linesOf(draft.negativeKeywordsText).map(text => ({text, matchType: draft.negativeMatch || 'PHRASE'})),
        excludedUrls: linesOf(draft.excludedUrlsText),
        assetGroups: draft.groups.map(g => {
          const group = {
            name: g.name.trim(), finalUrl: g.finalUrl.trim(),
            copy: TEXT_ORDER.reduce((acc, role) => (acc[role] = cleanList(g.copy[role]), acc), {}),
            assets: g.assets.map(a => ({id: String(a.id), role: a.role})),
            searchThemes: cleanList(g.themes),
            audienceIds: g.audienceId ? [String(g.audienceId)] : []
          };
          // products is refused outright when no Merchant Center link is
          // selected, so the key does not travel at all in that case.
          if (draft.merchantId) {
            group.products = g.productMode === 'ALL'
              ? {mode: 'ALL', confirmedAll: !!g.confirmedAll}
              : {mode: 'ITEM_IDS', itemIds: itemIdsOf(g)};
          }
          return group;
        })
      };
      if (draft.bidding === 'TARGET_CPA') plan.targetCpa = String(draft.targetCpa || '').trim();
      if (draft.bidding === 'TARGET_ROAS') plan.targetRoasPercent = String(draft.targetRoasPercent || '').trim();
      if (draft.merchantId) { plan.merchantId = String(draft.merchantId); plan.feedLabel = draft.feedLabel.trim(); }
      return plan;
    }

    /* Rehydrate a server-saved plan. A draft from a different client or
       account is not loaded at all -- carrying copy across accounts is how a
       campaign ends up pointed at the wrong customer id. */
    function fromPlan(plan) {
      if (!plan || typeof plan !== 'object') return;
      if (plan.clientSlug !== ctx.clientSlug || String(plan.customerId) !== String(ctx.customerId)) {
        statusText = 'A saved draft was found for a different client or account, so it was not loaded.';
        statusError = true;
        return;
      }
      const d = blankDraft();
      d.name = plan.name || '';
      d.budgetType = plan.budgetType || 'DAILY';
      d.dailyBudget = plan.dailyBudget || '';
      d.startDate = plan.startDate || ctx.accountToday || '';
      d.endDate = plan.endDate || '';
      d.languageId = plan.languageId || '';
      d.geoTargetType = plan.geoTargetType === 'PRESENCE' ? 'PRESENCE' : 'PRESENCE_OR_INTEREST';
      d.allCountries = !!plan.allCountries;
      d.locations = Array.isArray(plan.locations) ? plan.locations.map(String) : (plan.locationId ? [String(plan.locationId)] : []);
      d.excludedLocations = Array.isArray(plan.excludedLocations) ? plan.excludedLocations.map(String) : [];
      // Seed the chip labels from the pre-read catalog and the presets; a
      // location searched live and then reloaded shows its id until it is
      // searched again (its name is not in the compiled plan).
      d.geoDisplay = {};
      d.locations.concat(d.excludedLocations).forEach(id => {
        if (id === GEO.US.id) d.geoDisplay[id] = {id: id, name: GEO.US.name, canonicalName: GEO.US.name, reach: null, targetType: 'Country'};
        else if (id === GEO.CA.id) d.geoDisplay[id] = {id: id, name: GEO.CA.name, canonicalName: GEO.CA.name, reach: null, targetType: 'Country'};
        else { const c = find('locations', id); if (c) d.geoDisplay[id] = {id: id, name: c.name, canonicalName: c.name, reach: null, targetType: c.targetType || ''}; }
      });
      d.proximities = Array.isArray(plan.proximities) ? plan.proximities.map(p => p.place
        ? ({radius: p.radius, unit: p.unit === 'KILOMETERS' ? 'KILOMETERS' : 'MILES', place: p.place, countryCode: p.countryCode || 'US'})
        : ({radius: p.radius, unit: p.unit === 'KILOMETERS' ? 'KILOMETERS' : 'MILES', lat: p.lat, lon: p.lon, label: p.label || ''})) : [];
      d.bidding = BIDDING_CHOICES.some(c => c[0] === plan.bidding) ? plan.bidding : 'MAXIMIZE_CONVERSIONS';
      d.targetCpa = plan.targetCpa || '';
      d.lifecycleMode = ['STANDARD', 'NEW_CUSTOMER_ONLY', 'BID_HIGHER_FOR_NEW'].indexOf(plan.lifecycleMode) >= 0 ? plan.lifecycleMode : 'STANDARD';
      d.newCustomerValue = plan.newCustomerValue || '';
      d.targetRoasPercent = plan.targetRoasPercent || '';
      d.goalMode = plan.goalMode === 'SELECTED_ACTIONS' ? 'SELECTED_ACTIONS' : 'ACCOUNT_DEFAULT';
      d.conversionActionIds = Array.isArray(plan.conversionActionIds) ? plan.conversionActionIds.map(String) : [];
      AUTOMATION_FIELDS.forEach(([key]) => { d.automation[key] = !!(plan.automation && plan.automation[key]); });
      d.merchantId = plan.merchantId ? String(plan.merchantId) : '';
      d.feedLabel = plan.feedLabel || '';
      d.euPoliticalAdvertising = plan.euPoliticalAdvertising === true ? 'yes' : plan.euPoliticalAdvertising === false ? 'no' : '';
      const negs = Array.isArray(plan.negativeKeywords) ? plan.negativeKeywords.filter(n => n && n.text) : [];
      d.negativeKeywordsText = negs.map(n => String(n.text)).join('\n');
      d.negativeMatch = negs.length && ['EXACT', 'PHRASE', 'BROAD'].indexOf(negs[0].matchType) >= 0 ? negs[0].matchType : 'PHRASE';
      d.excludedUrlsText = Array.isArray(plan.excludedUrls) ? plan.excludedUrls.map(String).join('\n') : '';
      const groups = Array.isArray(plan.assetGroups) ? plan.assetGroups : [];
      d.groups = groups.length ? groups.map(g => {
        const group = blankGroup();
        group.name = g.name || '';
        group.finalUrl = g.finalUrl || '';
        TEXT_ORDER.forEach(role => {
          const values = Array.isArray(g.copy && g.copy[role]) ? g.copy[role].map(String) : [];
          group.copy[role] = values.length ? values : blankGroup().copy[role];
        });
        group.assets = Array.isArray(g.assets) ? g.assets.filter(a => a && a.id && a.role).map(a => ({id: String(a.id), role: a.role})) : [];
        group.themes = Array.isArray(g.searchThemes) && g.searchThemes.length ? g.searchThemes.map(String) : [''];
        group.audienceId = Array.isArray(g.audienceIds) && g.audienceIds.length ? String(g.audienceIds[0]) : '';
        if (g.products && g.products.mode === 'ITEM_IDS') {
          group.productMode = 'ITEM_IDS';
          group.itemIdsText = (Array.isArray(g.products.itemIds) ? g.products.itemIds : []).join('\n');
        } else if (g.products) {
          group.productMode = 'ALL';
          group.confirmedAll = g.products.confirmedAll === true;
        }
        return group;
      }) : [blankGroup()];
      draft = d;
      activeKey = draft.groups[0].key;
    }

    /* ---- mutation bookkeeping ---------------------------------------- */

    /* Any edit invalidates BOTH the validation result and the approval token.
       The token is bound server-side to the hash of one exact operation list;
       publishing after an edit would publish something nobody approved, and
       leaving a stale green panel on screen is how that happens. */
    function touch() {
      validation = null;
      if (approval) { approval = null; statusLink = ''; statusText = 'The plan changed, so the previous approval no longer applies. Validate and approve again.'; statusError = false; }
      queueSave();
    }
    function queueSave() {
      if (published) return;                      // a published campaign is not a draft any more
      clearTimeout(saveTimer);
      saveState = 'Saving draft…';
      saveTimer = setTimeout(() => { saveNow().catch(() => {}); }, 1200);
      paintSave();
    }
    function saveNow() {
      clearTimeout(saveTimer);
      const plan = buildPlan();
      saveTail = saveTail.catch(() => {}).then(() => service.saveDraft(plan, payload.slot));
      return saveTail.then(result => {
        saveState = 'Draft saved' + (result && result.revision ? ' (revision ' + result.revision + ')' : '') + '.';
        paintSave();
        return result;
      }, e => {
        // Never a silent failure: a draft the operator believes is saved and
        // is not is worse than no autosave at all.
        saveState = e.unread ? e.message : 'Draft NOT saved: ' + e.message;  // Round 926
        paintSave();
        throw e;
      });
    }
    function paintSave() {
      const el = root.querySelector('[data-save]');
      if (el) { el.textContent = saveState; el.classList.toggle('is-error', /NOT saved|could not be read/.test(saveState)); /* Round 926 */ }
    }
    // Round 104: Generate headlines / descriptions. One panel at a time,
    // keyed by role; candidates carry their own character counts, and the
    // operator picks, the way Google's "Choose up to 5" works.
    let gen = null; // {role, items:[{text,chars,why,checked}], dropped:[], error:''}
    function genPanel(role, rule) {
      if (!gen || gen.role !== role) return '';
      if (gen.error) return `<div class="pmaxv2-note is-error">${esc(gen.error)} ${btn('Close', 'gen-close', {cls: 'pmaxv2-mini'})}</div>`;
      const picked = gen.items.filter(x => x.checked).length;
      return `<div class="pmaxv2-gen" data-gen-panel="${role}">
        <p class="pmaxv2-muted">Generated under September's copy rules. Choose the lines to add; each shows its own count against ${rule.chars}.</p>
        ${gen.items.map((it, i) => `<label class="pmaxv2-check"><input type="checkbox" data-gen-pick="${i}"${it.checked ? ' checked' : ''}> <span>${esc(it.text)}</span> <span class="pmaxv2-count">${it.chars}/${rule.chars}</span>${it.why ? ` <span class="pmaxv2-muted">· ${esc(it.why)}</span>` : ''}${it.checks && it.checks.reasons && it.checks.reasons.length ? `<span class="pmaxv2-warn">${esc(it.checks.reasons.join(' '))}</span>` : ''}</label>`).join('')}
        ${gen.dropped.length ? `<p class="pmaxv2-muted">${gen.dropped.length} line${gen.dropped.length === 1 ? '' : 's'} discarded by the rules: ${gen.dropped.map(d => esc(d.reason)).join(', ')}.</p>` : ''}
        <div class="pmaxv2-row">${btn('Add ' + picked + ' selected', 'gen-add', {cls: 'pmaxv2-mini', primary: true, disabled: !picked, extra: `data-role="${role}"`})}${btn('Generate again', 'gen', {cls: 'pmaxv2-mini', disabled: busy, extra: `data-role="${role}"`})}${btn('Close', 'gen-close', {cls: 'pmaxv2-mini'})}</div>
      </div>`;
    }
    async function runGenerate(role) {
      const g = active(), rule = TEXT_RULES[role];
      if (!g || !rule) return;
      const existing = cleanList(g.copy[role]);
      const room = rule.max - existing.length;
      if (room <= 0) { say('This asset group already has the maximum ' + rule.label.toLowerCase() + '. Remove one to generate more.', true); return; }
      busy = true; gen = {role, items: [], dropped: [], error: ''}; render(); say('Generating ' + rule.label.toLowerCase() + '…');
      try {
        const out = await service.generateCopy({platform: 'google', role, count: Math.min(rule.max, room + 3),
          brief: {campaign: draft.name, group: g.name, finalUrl: g.finalUrl, searchThemes: cleanList(g.themes),
                  existing, facts: cleanList(g.copy.LONG_HEADLINE).concat(cleanList(g.copy.DESCRIPTION))}});
        gen = {role, items: (out.candidates || []).map(x => ({...x, checked: false})), dropped: out.dropped || [], error: ''};
        say(gen.items.length ? gen.items.length + ' ' + rule.label.toLowerCase() + ' ready to choose from.' : 'The model returned nothing the rules would keep. Generate again.', !gen.items.length);
      } catch (err) {
        gen = {role, items: [], dropped: [], error: err.message};
        say(err.message, true);
      } finally { busy = false; render(); }
    }
    function say(message, isError, link) {
      statusText = message || ''; statusError = !!isError; statusLink = link || '';
      const el = root.querySelector('[data-status]');
      if (el) { el.innerHTML = statusHtml(); el.classList.toggle('is-error', statusError); }
    }
    // Round 563: the status line, with the lost create's check page when
    // there is one (a plain link: nothing is sent from here).
    function statusHtml() {
      return esc(statusText) + (statusLink ? ` <a class="pmaxv2-lostlink" href="${esc(statusLink)}">Checked the account? Settle this try</a>` : '');
    }

    /* ---- rendering --------------------------------------------------- */

    function rail() {
      const all = localIssues();
      return `<nav class="pmaxv2-rail" aria-label="Campaign builder steps">${STEPS.map((label, i) => {
        const count = i < 3 ? all.filter(x => x.step === i).length : all.length;
        const done = count === 0;
        return `<button type="button" class="pmaxv2-step${i === step ? ' is-current' : ''}${done ? ' is-done' : ''}" data-pm="step" data-step="${i}"${i === step ? ' aria-current="step"' : ''}>
          <span class="pmaxv2-stepno" aria-hidden="true">${done ? '✓' : i + 1}</span>
          <span class="pmaxv2-steptext"><span class="pmaxv2-steplabel">${esc(label)}</span>
          <span class="pmaxv2-stepnote" data-stepnote="${i}">${done ? (i === 3 ? 'Nothing outstanding' : 'Complete') : count + ' to fix'}</span></span>
        </button>`;
      }).join('')}${draftsNote()}</nav>`;
    }
    // Round 104: which draft slot this is, and the others this person has
    // saved for the client, each a link that reloads the page on that slot.
    function draftsNote() {
      const slot = payload.slot || '';
      const others = (payload.drafts || []).filter(d => (d.slot || '') !== slot);
      const here = (global.location.pathname || '') + '?draft=';
      return `<p class="pmaxv2-muted pmaxv2-drafts">Draft: <strong>${esc(slot || 'main')}</strong>${others.length ? ' · others: ' + others.map(d => `<a href="${esc(here + encodeURIComponent(d.slot || ''))}">${esc(d.slot || 'main')}${d.name ? ' (' + esc(d.name) + ')' : ''}</a>`).join(', ') : ''}</p>`;
    }

    function field(id, label, inner, hint) {
      return `<div class="pmaxv2-field"><label for="${esc(id)}">${esc(label)}</label>${inner}${hint ? `<small class="pmaxv2-muted">${hint}</small>` : ''}</div>`;
    }
    function input(id, bind, value, attrs) {
      return `<input id="${esc(id)}" data-bind="${esc(bind)}" data-k="${esc(bind)}" value="${esc(value)}" ${attrs || 'type="text" autocomplete="off"'}>`;
    }
    function select(id, bind, value, options, placeholder) {
      return `<select id="${esc(id)}" data-bind="${esc(bind)}" data-k="${esc(bind)}">
        ${placeholder ? `<option value=""${value ? '' : ' selected'}>${esc(placeholder)}</option>` : ''}
        ${options.map(o => `<option value="${esc(o.value)}"${o.disabled ? ' disabled' : ''}${String(o.value) === String(value) ? ' selected' : ''}>${esc(o.label)}</option>`).join('')}
      </select>`;
    }

    function campaignStep() {
      const micros = toMicros(draft.dailyBudget);
      const total = draft.budgetType === 'TOTAL';
      const unverified = unverifiedGoals();
      const budgetNote = (() => {
        if (!draft.dailyBudget.trim()) return ['', total ? 'A total amount spent over the campaign window.' : 'An average amount Google spends per day.'];
        if (!micros) return ['is-error', 'Enter a positive decimal amount, for example 50.00.'];
        return ['is-ok', total ? money(microsToUnits(micros)) + ' total over the campaign.' : money(microsToUnits(micros)) + ' a day · about ' + money(microsToUnits(micros) * 30.4) + ' over a 30.4-day month.'];
      })();
      const budgetTypeCard = (val, title, desc) => `<button type="button" class="pmaxv2-choice" data-pm="budgettype" data-value="${val}" aria-pressed="${(val === 'TOTAL') === total}"><strong>${title}</strong><span>${desc}</span></button>`;
      const budgetTypeCards = `<div class="pmaxv2-choices">${budgetTypeCard('DAILY', 'Average daily budget', 'An average amount per day. No start or end date required.')}${budgetTypeCard('TOTAL', 'Total campaign budget', 'A fixed amount over the campaign. Needs a start and an end date.')}</div>`;
      const merchantLinks = items('merchants');
      const blocked = merchantLinks.filter(m => m.status !== 'ENABLED');
      return `<section class="pmaxv2-panel" aria-labelledby="pm-h-campaign">
        <h3 id="pm-h-campaign">Campaign</h3>
        <p class="pmaxv2-muted">${esc(ctx.clientSlug || '')} · account ${esc(ctx.customerId || '')} · ${esc(ctx.currency || '')}. The campaign is created paused.</p>
        ${ctx.accountCurrency && ctx.currency && ctx.accountCurrency !== ctx.currency ? `<div class="pmaxv2-note is-error">The Google Ads account bills in ${esc(ctx.accountCurrency)} but this draft is in ${esc(ctx.currency)}. The compiler refuses that mismatch.</div>` : ''}
        <h4>Budget</h4>${budgetTypeCards}
        <div class="pmaxv2-grid">
          ${field('pm-name', 'Campaign name', input('pm-name', 'name', draft.name, 'type="text" maxlength="128" autocomplete="off"'), 'Up to 128 characters.')}
          ${field('pm-budget', (total ? 'Total budget (' : 'Daily budget (') + esc(ctx.currency || '') + ')', input('pm-budget', 'dailyBudget', draft.dailyBudget, 'type="text" inputmode="decimal" autocomplete="off" placeholder="50.00"') +
            `<p class="pmaxv2-live ${budgetNote[0]}" data-budget-note>${esc(budgetNote[1])}</p>`, 'A decimal amount in the account currency.')}
          ${field('pm-start', 'Start date', input('pm-start', 'startDate', draft.startDate, 'type="date"' + (ctx.accountToday ? ' min="' + esc(ctx.accountToday) + '"' : '')),
            ctx.accountToday ? 'Today in the account time zone is <strong>' + esc(ctx.accountToday) + '</strong>' + (ctx.timezone ? ' (' + esc(ctx.timezone) + ')' : '') + '. This is the account’s date, not your computer’s.'
                             : '<span class="pmaxv2-warn">The server did not send the account’s current date, so this field was left empty rather than guessed from your browser clock.</span>')}
          ${field('pm-end', 'End date (optional)', input('pm-end', 'endDate', draft.endDate, 'type="date"' + (draft.startDate ? ' min="' + esc(draft.startDate) + '"' : '')), 'Leave empty to run until paused.')}
          ${complete('languages')
            ? field('pm-language', 'Language', select('pm-language', 'languageId', draft.languageId, items('languages').map(l => ({value: l.id, label: l.name})), 'Select a language…'))
            : `<div class="pmaxv2-field pmaxv2-wide">${unavailable('languages', 'Languages')}</div>`}
        </div>
        ${locationPanel()}

        <h4>Bidding</h4>
        <div class="pmaxv2-choices">
          ${BIDDING_CHOICES.map(([id, label, blurb]) => {
            const isValue = VALUE_BIDDING.indexOf(id) >= 0;
            const stop = isValue && complete('conversionActions') && (unverified.length > 0 || !resolvedGoals().length);
            const why = !complete('conversionActions') ? '' :
              (!resolvedGoals().length ? 'No goal is resolved yet, so value bidding cannot be checked. Choose goals first.'
                : unverified.length ? 'These goals have no verified conversion values: ' + unverified.map(a => a.name).join(', ') + '. Fix that on the Goals step or bid on conversions instead.' : '');
            return `<button type="button" class="pmaxv2-choice" data-pm="bidding" data-value="${id}" aria-pressed="${draft.bidding === id}"${stop ? ' disabled' : ''}>
              <strong>${esc(label)}</strong><span>${esc(blurb)}</span>${stop ? `<span class="pmaxv2-warn">${esc(why)}</span>` : ''}</button>`;
          }).join('')}
        </div>
        ${draft.bidding === 'TARGET_CPA' ? `<div class="pmaxv2-grid">${field('pm-cpa', 'Target CPA (' + esc(ctx.currency || '') + ')', input('pm-cpa', 'targetCpa', draft.targetCpa, 'type="text" inputmode="decimal" autocomplete="off" placeholder="25.00"'), 'What you are willing to pay for one conversion.')}</div>` : ''}
        ${draft.bidding === 'TARGET_ROAS' ? `<div class="pmaxv2-grid">${field('pm-roas', 'Target ROAS (%)', input('pm-roas', 'targetRoasPercent', draft.targetRoasPercent, 'type="text" inputmode="decimal" autocomplete="off" placeholder="400"'), '400 means four units of conversion value for every unit spent.')}</div>` : ''}

        <h4>Customer acquisition</h4>
        <div class="pmaxv2-grid">
          ${field('pm-lifecycle', 'Who this campaign bids for', select('pm-lifecycle', 'lifecycleMode', draft.lifecycleMode || 'STANDARD', [{value: 'STANDARD', label: 'All customers'}, {value: 'NEW_CUSTOMER_ONLY', label: 'New customers only'}, {value: 'BID_HIGHER_FOR_NEW', label: 'Bid higher for new customers'}]), 'Google decides who counts as existing from the account’s customer lists tagged as purchasers plus its own signals. New customers only excludes them; bid higher keeps them and pays more for new ones.')}
          ${draft.lifecycleMode && draft.lifecycleMode !== 'STANDARD' ? field('pm-ncv', 'New customer value (' + esc(ctx.currency || '') + ')', input('pm-ncv', 'newCustomerValue', draft.newCustomerValue, 'type="text" inputmode="decimal" autocomplete="off" placeholder="25.00"'), 'The extra value Google credits to a new customer’s first conversion. Required on the account’s acquisition goal; it does not change your target CPA.') : ''}
        </div>

        <h4>Merchant Center</h4>
        ${complete('merchants') ? (merchantLinks.length ? `
          <div class="pmaxv2-grid">
            ${field('pm-merchant', 'Product feed', select('pm-merchant', 'merchantId', draft.merchantId,
              // A link state Google did not report is unknown, not denied. Blocking on
            // an absent answer would hide every merchant on the account, which is
            // exactly what happened while the read was failing.
            merchantLinks.map(m => ({value: m.id,
              label: 'Merchant ' + m.id + (m.status && m.status !== 'UNKNOWN' ? ' · ' + m.status : '')
                + (m.status && m.status !== 'UNKNOWN' && m.status !== 'ENABLED' ? ', not selectable' : ''),
              disabled: !!m.status && m.status !== 'UNKNOWN' && m.status !== 'ENABLED'})),
              'No product feed (not a retail campaign)'), 'Only links Merchant Center has accepted can be used.')}
            ${draft.merchantId ? field('pm-feed', 'Feed label', input('pm-feed', 'feedLabel', draft.feedLabel, 'type="text" maxlength="20" autocomplete="off"'), 'The feed label on the products this campaign may advertise, 1–20 characters.') : ''}
          </div>
          ${blocked.length ? `<div class="pmaxv2-note">${blocked.map(m => `Merchant ${esc(m.id)} is <strong>${esc(m.status || 'UNKNOWN')}</strong>, so it cannot be selected. Accept the link in Merchant Center and retry the account read.`).join('<br>')}</div>` : ''}`
          : '<p class="pmaxv2-muted">This account has no Merchant Center links. Product selection is not part of this campaign.</p>')
          : unavailable('merchants', 'Merchant Center links')}

        <h4>Exclusions</h4>
        <p class="pmaxv2-muted">Performance Max accepts keywords and brands only as negatives, and URL exclusions are what keep final URL expansion off pages nobody chose.</p>
        <div class="pmaxv2-grid">
          ${field('pm-negatives', 'Negative keywords (optional)', `<textarea id="pm-negatives" data-bind="negativeKeywordsText" data-k="negativeKeywordsText" rows="5" spellcheck="false">${esc(draft.negativeKeywordsText)}</textarea>`, 'One per line, up to ' + NEGATIVE_KEYWORD_MAX + ' here. Google allows 10,000 per campaign; a list that size belongs in a shared negative keyword list in Google Ads.')}
          ${field('pm-negmatch', 'Negative match type', select('pm-negmatch', 'negativeMatch', draft.negativeMatch, [{value: 'PHRASE', label: 'Phrase'}, {value: 'EXACT', label: 'Exact'}, {value: 'BROAD', label: 'Broad'}]), 'Applied to every negative keyword above.')}
          ${field('pm-excluded', 'Excluded URLs (optional)', `<textarea id="pm-excluded" data-bind="excludedUrlsText" data-k="excludedUrlsText" rows="5" spellcheck="false">${esc(draft.excludedUrlsText)}</textarea>`, 'One per line, up to ' + EXCLUDED_URL_MAX + '. Pages final URL expansion may never send traffic to. An asset group’s own final URL cannot be excluded.')}
        </div>

        <h4>Declarations</h4>
        <div class="pmaxv2-grid">
          ${field('pm-eu', 'EU political advertising', select('pm-eu', 'euPoliticalAdvertising', draft.euPoliticalAdvertising, [{value: 'no', label: 'Does not contain EU political advertising'}, {value: 'yes', label: 'Contains EU political advertising'}], 'Choose…'), 'Google requires this on every new campaign. It is a statement about the ads, so it is yours to make; the builder does not default it.')}
        </div>
      </section>`;
    }

    function goalsStep() {
      const actions = items('conversionActions'), primaries = actions.filter(a => a.accountPrimary === true);
      const unverified = unverifiedGoals();
      const standardsMissing = draft.goalMode === 'SELECTED_ACTIONS' && (!complete('standardGoals') || !items('standardGoals').length);
      return `<section class="pmaxv2-panel" aria-labelledby="pm-h-goals">
        <h3 id="pm-h-goals">What this campaign optimizes toward</h3>
        ${ctx.conversionCustomerId && ctx.customerId && ctx.conversionCustomerId !== ctx.customerId
          ? `<div class="pmaxv2-note is-error">Conversion tracking lives in account ${esc(ctx.conversionCustomerId)}, not ${esc(ctx.customerId)}. This builder cannot create a custom goal in another account; configure one in the conversion account first.</div>` : ''}
        ${complete('conversionActions') ? `
        <div class="pmaxv2-choices">
          <button type="button" class="pmaxv2-choice" data-pm="goalmode" data-value="ACCOUNT_DEFAULT" aria-pressed="${draft.goalMode === 'ACCOUNT_DEFAULT'}">
            <strong>The account’s primary goals</strong><span>The campaign follows whatever is primary for the account at serve time. Nothing in the plan pins it.</span></button>
          <button type="button" class="pmaxv2-choice" data-pm="goalmode" data-value="SELECTED_ACTIONS" aria-pressed="${draft.goalMode === 'SELECTED_ACTIONS'}">
            <strong>These specific conversion actions</strong><span>The exact set is pinned to this campaign and every standard account goal is switched off for it, so the set cannot widen.</span></button>
        </div>
        ${draft.goalMode === 'ACCOUNT_DEFAULT' ? `
          <div class="pmaxv2-note">The campaign will optimize toward whatever the account’s primary goals are <strong>at serve time</strong>. That set can change after this campaign is approved and published, and no operation in this plan pins it. What is primary right now:</div>
          ${primaries.length ? `<ul class="pmaxv2-list">${primaries.map(a => `<li><strong>${esc(a.name)}</strong> <span class="pmaxv2-muted">${esc(a.category)} · ${esc(a.origin)}</span>${a.valueVerified === true ? `<span class="pmaxv2-chip is-ok">${a.valueEvidence === 'recorded' ? 'values recorded' : 'values verified'}</span>` : '<span class="pmaxv2-chip is-warn">no verified values</span>'}</li>`).join('')}</ul>`
            : '<div class="pmaxv2-note is-error">This account returned no primary conversion actions, so there is no account default to follow. The compiler refuses this mode until conversion settings are fixed.</div>'}
        ` : `
          ${standardsMissing ? '<div class="pmaxv2-note is-error">Standard conversion goal coverage is unavailable. The compiler disables every standard goal to guarantee an exact set, and it refuses to claim that guarantee without the coverage. Retry the account read before validating.</div>' : ''}
          ${valueBidding() ? `<div class="pmaxv2-note">You chose value bidding (${esc(draft.bidding === 'TARGET_ROAS' ? 'Target ROAS' : 'Maximize conversion value')}), so only actions with verified conversion values can be selected.</div>` : ''}
          <div class="pmaxv2-actions-list" role="group" aria-label="Conversion actions">
            ${actions.length ? actions.map(a => {
              const chosen = draft.conversionActionIds.indexOf(String(a.id)) >= 0;
              const noValue = valueBidding() && a.valueVerified !== true;
              const off = a.enabled !== true;
              const stop = (noValue || off) && !chosen;
              const why = off ? 'Disabled in Google Ads.' : noValue ? 'No verified conversion values, and value bidding needs them on every goal.' : '';
              return `<label class="pmaxv2-pick${stop ? ' is-disabled' : ''}" for="pm-ca-${esc(a.id)}">
                <input type="checkbox" id="pm-ca-${esc(a.id)}" data-action-id="${esc(a.id)}" data-k="ca:${esc(a.id)}"${chosen ? ' checked' : ''}${stop ? ' disabled' : ''}>
                <span><strong>${esc(a.name)}</strong>
                <span class="pmaxv2-muted">${esc(a.category)} · ${esc(a.origin)}</span>
                ${a.accountPrimary === true ? '<span class="pmaxv2-chip is-accent">account primary</span>' : ''}
                ${a.valueVerified === true ? `<span class="pmaxv2-chip is-ok">${a.valueEvidence === 'recorded' ? 'values recorded' : 'values verified'}</span>` : '<span class="pmaxv2-chip is-warn">no verified values</span>'}
                ${off ? '<span class="pmaxv2-chip is-warn">disabled</span>' : ''}
                ${why ? `<span class="pmaxv2-warn">${esc(why)}</span>` : ''}</span></label>`;
            }).join('') : '<p class="pmaxv2-muted">This account returned no enabled conversion actions.</p>'}
          </div>
          ${valueBidding() && unverified.length ? `<div class="pmaxv2-note is-error">These selected actions have no verified values, so value bidding will be refused: ${esc(unverified.map(a => a.name).join(', '))}.</div>` : ''}
        `}` : unavailable('conversionActions', 'Conversion actions')}

        ${conversionCreateBlock()}

        <h4>Asset optimization</h4>
        <p class="pmaxv2-muted">Each setting is sent explicitly, on or off. There is no "leave it to Google" value in the plan.</p>
        ${(() => {
          const supported = Array.isArray(ctx.automationTypes) ? ctx.automationTypes : [];
          const needed = ['FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION', 'TEXT_ASSET_AUTOMATION', 'GENERATE_IMAGE_ENHANCEMENT', 'GENERATE_IMAGE_EXTRACTION', 'GENERATE_ENHANCED_YOUTUBE_VIDEOS'];
          const missing = needed.filter(x => supported.indexOf(x) < 0);
          return missing.length ? `<div class="pmaxv2-note is-error">The configured Google API version has not been verified for: ${esc(missing.join(', '))}. The compiler refuses the plan until that is resolved.</div>` : '';
        })()}
        <div class="pmaxv2-toggles">
          ${AUTOMATION_FIELDS.map(([key, label, blurb]) => {
            const on = !!draft.automation[key];
            return `<label class="pmaxv2-toggle${key === 'finalUrlExpansion' && on ? ' is-warned' : ''}" for="pm-auto-${key}">
              <input type="checkbox" id="pm-auto-${key}" data-auto="${key}" data-k="auto:${key}"${on ? ' checked' : ''}>
              <span><strong>${esc(label)}</strong> <span class="pmaxv2-chip ${on ? 'is-accent' : ''}">${on ? 'On' : 'Off'}</span>
              <span class="${key === 'finalUrlExpansion' ? 'pmaxv2-warn' : 'pmaxv2-muted'}">${esc(blurb)}</span></span></label>`;
          }).join('')}
        </div>
      </section>`;
    }

    /* Round 40: assets are chosen the same way as Demand Gen -- a slot per
       role with an Add button that opens the shared popup -- instead of one
       grid of role checkboxes. The data model is unchanged: g.assets stays
       a list of {id, role}, an asset used in two roles is added in each
       role's popup, and roleProblem still gates what an asset may become. */
    const roleIds = (g, role) => g.assets.filter(a => a.role === role).map(a => String(a.id));
    const roleList = role => items('assets').filter(a =>
      role === 'YOUTUBE_VIDEO' ? a.type === 'YOUTUBE_VIDEO' : a.type === 'IMAGE');
    const roleMeta = role => role === 'YOUTUBE_VIDEO'
      ? {label: 'YouTube videos', max: VIDEO_MAX, hint: 'Google Ads YouTube video assets on this account.'}
      : {label: IMAGE_RULES[role].label, max: IMAGE_RULES[role].max,
         hint: `${IMAGE_RULES[role].shape}, at least ${IMAGE_RULES[role].w}×${IMAGE_RULES[role].h}px. ${IMAGE_RULES[role].min ? 'Required.' : 'Optional.'}`};

    function assetSlots(g) {
      const roles = IMAGE_ORDER.concat(['YOUTUBE_VIDEO']);
      return roles.map(role => {
        const m = roleMeta(role);
        return AP.slot({name: role, label: m.label, hint: m.hint,
                        chosen: roleIds(g, role), list: roleList(role), max: m.max});
      }).join('');
    }

    function pickerOverlay() {
      if (!picker) return '';
      const g = active();
      if (!g) return '';
      const m = roleMeta(picker);
      return AP.overlay({name: picker, title: 'Choose ' + m.label.toLowerCase(),
                         hint: m.hint, list: roleList(picker), chosen: roleIds(g, picker),
                         query: assetQuery, max: m.max,
                         problem: a => roleProblem(a, picker),
                         // Images can be uploaded from here. A YouTube video
                         // cannot: Google takes video assets by video id from
                         // a YouTube channel, not as a file, and a control
                         // that looked like it accepted one would be a lie.
                         upload: picker === 'YOUTUBE_VIDEO' ? null : {
                           busy: upload.busy, message: upload.message,
                           bad: upload.bad,
                           note: IMAGE_RULES[picker]
                             ? `${IMAGE_RULES[picker].shape}, at least ${IMAGE_RULES[picker].w}×${IMAGE_RULES[picker].h}px, up to 5,120 KB. It is added to this Google Ads account.`
                             : ''}});
    }

    /* Round 64. The upload is the builder's, not the picker's: the builder
       holds the account context and the service, so it owns the request and
       the picker is only told what to draw. */
    let upload = {busy: false, message: '', bad: false};

    async function uploadImages(files, role) {
      const list = Array.from(files || []).filter(Boolean);
      if (!list.length) return;
      upload = {busy: true, message: `Uploading ${list.length} file${list.length > 1 ? 's' : ''}…`, bad: false};
      repaintPicker();
      const added = [];
      try {
        for (const file of list) {
          // Two guarded doors, both of which already existed: the library
          // stores and checks the bytes, the push creates the account asset
          // through the writer publishing uses. Nothing new is opened here.
          const saved = await service.uploadImage(file, role);
          const pushed = await service.pushImageToGoogle(saved.id);
          if (pushed && pushed.id) added.push(String(pushed.id));
        }
        // The catalog is the account's, so it has to be re-read before the
        // new asset can be offered. Inventing a row for it here would be
        // claiming the account holds something September has not seen.
        const next = await service.context();
        if (next && typeof next === 'object') ctx = next;
        const ids = items('assets').map(a => String(a.id));
        const landed = added.filter(rn => ids.some(id => String(rn).endsWith('/' + id)));
        upload = {busy: false, bad: false,
                  message: added.length
                    ? `${added.length} uploaded and now in the account. ${landed.length === added.length ? 'Pick it below.' : 'Google may take a moment to list it; search or reopen if it is not below yet.'}`
                    : 'Nothing was uploaded.'};
      } catch (err) {
        upload = {busy: false, bad: true,
                  /* Round 926: never "did not complete" over an unread answer. */
                  message: err.unread ? (added.length ? added.length + ' uploaded. Reload the page to see them before you upload again.' : err.message)
                    : 'The upload did not complete: ' + (err.message || 'unknown error') + '. Nothing partial was left selected.'};
      }
      render();
      const open = root.querySelector('.ap-overlay');
      if (!open) say(upload.message, upload.bad);
    }

    function repaintPicker() {
      const cur = root.querySelector('.ap-overlay');
      if (!cur) return;
      const grid = cur.querySelector('.ap-grid');
      const scroll = grid ? grid.scrollTop : 0;
      const tmp = document.createElement('div');
      tmp.innerHTML = pickerOverlay();
      const next = tmp.firstElementChild;
      if (!next) { cur.remove(); return; }
      cur.replaceWith(next);
      const g = next.querySelector('.ap-grid');
      if (g) g.scrollTop = scroll;
    }

    // Round 46: the account's saved TEXT assets, offered as reuse next to
    // any copy field (a business name, a headline, a description). A text
    // asset carries no role in Google's model, so each field filters the
    // pool by its own length; a failed read is simply no menu.
    function savedCopyFits(chars) {
      if (!complete('textAssets')) return [];
      const seen = new Set(), out = [];
      for (const a of items('textAssets')) {
        const t = String(a.text || '').trim();
        if (!t || glyphs(t) > chars || seen.has(t)) continue;
        seen.add(t); out.push(t);
        if (out.length >= 100) break;
      }
      return out;
    }
    function savedCopySelect(role, rule) {
      const opts = savedCopyFits(rule.chars);
      if (!opts.length) return '';
      return `<select class="pmaxv2-saved" data-saved-copy="${role}" aria-label="Insert a saved ${esc(rule.one.toLowerCase())}">
        <option value="">Insert a saved asset…</option>
        ${opts.map(t => `<option value="${esc(t)}">${esc(t.length > 60 ? t.slice(0, 57) + '…' : t)}</option>`).join('')}</select>`;
    }

    function copyBlock(g, role) {
      const rule = TEXT_RULES[role], values = g.copy[role], used = cleanList(values).length;
      const okCount = used >= rule.min && used <= rule.max;
      return `<section class="pmaxv2-copy">
        <header><h5>${esc(rule.label)}</h5>
          <span class="pmaxv2-muted">${rule.min}–${rule.max} entries · ${rule.chars} characters each</span>
          <span class="pmaxv2-chip ${okCount ? 'is-ok' : 'is-warn'}" data-copycount="${role}">${used} of ${rule.min}–${rule.max}</span>
          ${savedCopySelect(role, rule)}
        </header>
        ${values.map((value, i) => `<div class="pmaxv2-line">
          <label class="pmaxv2-sr" for="pm-c-${role}-${i}">${esc(rule.one)} ${i + 1}</label>
          <input id="pm-c-${role}-${i}" data-bind="copy:${role}:${i}" data-k="copy:${role}:${i}" type="text" autocomplete="off" value="${esc(value)}">
          <span class="pmaxv2-count${glyphs(value) > rule.chars ? ' is-over' : ''}" data-count data-max="${rule.chars}">${glyphs(value)}/${rule.chars}</span>
          ${rule.max > 1 ? btn('Remove', 'copy-remove', {cls: 'pmaxv2-mini', extra: `data-role="${role}" data-index="${i}" aria-label="Remove ${esc(rule.one)} ${i + 1}"`, disabled: values.length <= 1}) : ''}
        </div>`).join('')}
        ${rule.max > 1 ? btn('Add ' + rule.one.toLowerCase(), 'copy-add', {cls: 'pmaxv2-mini', extra: `data-role="${role}"`, disabled: values.length >= rule.max}) : ''}
        ${rule.max > 1 ? btn('Generate ' + rule.label.toLowerCase(), 'gen', {cls: 'pmaxv2-mini', extra: `data-role="${role}"`, disabled: busy || used >= rule.max}) : ''}
        ${rule.max > 1 ? genPanel(role, rule) : ''}
      </section>`;
    }

    function groupPanel(g) {
      const problems = groupIssues(g);
      const audiences = items('audiences');
      const customerScoped = audiences.filter(a => a.scope === 'CUSTOMER');
      const otherScoped = audiences.filter(a => a.scope !== 'CUSTOMER');
      return `<section class="pmaxv2-panel" aria-labelledby="pm-h-group">
        <header class="pmaxv2-grouphead">
          <h3 id="pm-h-group">${esc(g.name.trim() || 'Untitled asset group')}</h3>
          <span class="pmaxv2-chip ${problems.length ? 'is-warn' : 'is-ok'}" data-groupstate>${problems.length ? problems.length + ' to fix' : 'Ready for validation'}</span>
        </header>
        <div class="pmaxv2-grid">
          ${field('pm-gname', 'Asset group name', input('pm-gname', 'group.name', g.name, 'type="text" maxlength="128" autocomplete="off"'), 'Unique across the campaign.')}
          ${field('pm-gurl', 'Final URL', input('pm-gurl', 'group.finalUrl', g.finalUrl, 'type="url" inputmode="url" autocomplete="off" placeholder="https://example.com/page"'), 'HTTPS only, with no username or password in the URL.')}
        </div>

        <h4>Text assets</h4>
        ${TEXT_ORDER.map(role => copyBlock(g, role)).join('')}

        <h4>Creative</h4>
        ${complete('assets') ? `
          <p class="pmaxv2-muted" data-assetlinks>Up to ${ASSETS_PER_GROUP} asset links per group; ${g.assets.length} used.</p>
          ${assetSlots(g)}
        ` : unavailable('assets', 'The asset library')}

        <h4>Search themes</h4>
        <p class="pmaxv2-muted">Up to ${THEME_MAX}, ${THEME_CHARS} characters each. Themes tell Google what this group is about; they are not keyword targeting and they do not restrict anything.</p>
        ${g.themes.map((value, i) => `<div class="pmaxv2-line">
          <label class="pmaxv2-sr" for="pm-t-${i}">Search theme ${i + 1}</label>
          <input id="pm-t-${i}" data-bind="theme:${i}" data-k="theme:${i}" type="text" autocomplete="off" value="${esc(value)}">
          <span class="pmaxv2-count${glyphs(value) > THEME_CHARS ? ' is-over' : ''}" data-count data-max="${THEME_CHARS}">${glyphs(value)}/${THEME_CHARS}</span>
          ${btn('Remove', 'theme-remove', {cls: 'pmaxv2-mini', extra: `data-index="${i}" aria-label="Remove search theme ${i + 1}"`})}
        </div>`).join('')}
        ${btn('Add search theme', 'theme-add', {cls: 'pmaxv2-mini', disabled: g.themes.length >= THEME_MAX})}

        <h4>Audience signal</h4>
        <p class="pmaxv2-muted">One optional signal. A signal is guidance for Google’s model about who to start with. It is not a reach restriction, and the campaign will serve outside it.</p>
        ${complete('audiences') ? `
          <div class="pmaxv2-grid">
            ${field('pm-audience', 'Audience signal (optional)', select('pm-audience', 'group.audienceId', g.audienceId,
              customerScoped.map(a => ({value: a.id, label: a.name})), 'No audience signal'), 'Only reusable customer-scoped audiences can be attached to a new asset group.')}
          </div>
          ${otherScoped.length ? `<p class="pmaxv2-muted">${otherScoped.length} audience${otherScoped.length === 1 ? ' is' : 's are'} scoped to an existing asset group and cannot be moved to a new one, so they are not listed.</p>` : ''}
        ` : unavailable('audiences', 'Audiences')}
        ${audiencePanel()}

        ${draft.merchantId ? `
        <h4>Products</h4>
        <p class="pmaxv2-muted">Merchant ${esc(draft.merchantId)} · feed label ${esc(draft.feedLabel || 'not set')}.</p>
        <div class="pmaxv2-choices">
          <button type="button" class="pmaxv2-choice" data-pm="products" data-value="ALL" aria-pressed="${g.productMode === 'ALL'}"><strong>All products in the feed</strong><span>Every product with this feed label can be advertised by this group.</span></button>
          <button type="button" class="pmaxv2-choice" data-pm="products" data-value="ITEM_IDS" aria-pressed="${g.productMode === 'ITEM_IDS'}"><strong>Specific item IDs</strong><span>Only the item IDs you list; everything else in the feed is excluded.</span></button>
        </div>
        ${g.productMode === 'ALL' ? `<label class="pmaxv2-pick" for="pm-confirmall"><input type="checkbox" id="pm-confirmall" data-confirm-all data-k="confirmall"${g.confirmedAll ? ' checked' : ''}><span>I confirm this group should advertise <strong>every</strong> product with this feed label.</span></label>`
          : `<div class="pmaxv2-field"><label for="pm-items">Product item IDs</label>
             <textarea id="pm-items" data-bind="itemIds" data-k="itemIds" rows="6" placeholder="SKU-001&#10;SKU-002"></textarea>
             <small class="pmaxv2-muted">One per line · 1–${ITEM_MAX} · up to ${ITEM_CHARS} characters each · <span data-itemcount>${itemIdsOf(g).length}</span> listed.</small></div>`}` : ''}

        ${problems.length ? `<div class="pmaxv2-note is-warn"><strong>Before validation:</strong><ul>${problems.map(p => `<li>${esc(p.message)}</li>`).join('')}</ul></div>` : ''}
      </section>`;
    }

    /* Round 37 (Jefe: "audience and customer list" are not showing).

       They were not showing because a customer match list is NOT an
       Audience. Google's remarketing docs are explicit about the split:
       Audience is the primitive Performance Max targets, through an asset
       group signal, and UserList is what Search, Display and Video target
       directly. An account full of customer match and remarketing lists
       therefore has an empty audience picker, and the old builder rendered
       that as if the account simply had nothing.

       So both are read now, both are shown, and the difference is stated
       rather than hidden. A list can be wrapped in an Audience in one
       click, which is the only way it can become a signal here. */
    /* Round 41 (Jefe): the location panel is Google's own shape now, the
       shared geo picker, identical to the standard builders. Presets, the
       presence choice under Location options, a live search with reach, and
       include/exclude/radius. See geo-picker.js. */
    function geoItem(id) {
      const s = String(id);
      if (draft.geoDisplay[s]) return draft.geoDisplay[s];
      const c = find('locations', s);
      if (c) return {id: s, name: c.name, canonicalName: c.name, reach: null, targetType: c.targetType || ''};
      return {id: s, name: s, canonicalName: s, reach: null, targetType: ''};
    }
    function geoPreset() {
      if (geoCustom) return 'CUSTOM';
      if (draft.allCountries) return 'ALL';
      const L = draft.locations.map(String);
      if (L.length === 1 && L[0] === GEO.US.id) return 'US';
      if (L.length === 2 && L.indexOf(GEO.US.id) >= 0 && L.indexOf(GEO.CA.id) >= 0) return 'US_CA';
      return 'CUSTOM';
    }
    function geoState() {
      return {preset: geoPreset(), presence: draft.geoTargetType,
              optionsOpen: geoOptionsOpen, mode: geoMode, modalOpen: geoModalOpen,
              query: geoQuery, results: geoResults, loading: geoLoading, error: geoError,
              chosen: draft.locations.map(geoItem), excluded: draft.excludedLocations.map(geoItem),
              proximities: draft.proximities};
    }
    function repaintGeoResults() {
      const box = root.querySelector('[data-geo-results]');
      if (box) box.innerHTML = GEO.resultsHtml(geoState());
    }
    function runGeoSearch() {
      clearTimeout(geoTimer);
      const q = geoQuery.trim();
      if (q.length < 2) { geoResults = []; geoLoading = false; geoError = ''; repaintGeoResults(); return; }
      geoLoading = true; geoError = ''; repaintGeoResults();
      const seq = ++geoSeq;
      geoTimer = setTimeout(async () => {
        try {
          const r = await fetch('/c/' + encodeURIComponent(ctx.clientSlug) + '/geo/suggest?q=' + encodeURIComponent(q), {credentials: 'same-origin', headers: {Accept: 'application/json'}});
          let out = null; try { out = await r.json(); } catch (e) { out = null; }
          if (seq !== geoSeq) return;
          geoLoading = false;
          if (!r.ok) { geoResults = []; geoError = (out && (out.error || out.message)) || 'This could not be read just now. Try again in a minute.';  /* Round 926 */ }
          else if (out && out.state === 'complete') { geoResults = out.items || []; geoError = ''; }
          else { geoResults = []; geoError = (out && out.error) || (out ? 'The location search is unavailable right now.' : 'This could not be read just now. Try again in a minute.'); }
        } catch (e) { if (seq !== geoSeq) return; geoLoading = false; geoResults = []; geoError = 'The location search could not run: ' + e.message; }
        repaintGeoResults();
      }, 300);
    }
    function geoRemember(item) {
      draft.geoDisplay[String(item.id)] = {
        id: String(item.id), name: item.name, canonicalName: item.canonicalName || item.name,
        reach: (item.reach === undefined ? null : item.reach), targetType: item.targetType || '',
        parents: Array.isArray(item.parents) ? item.parents.slice() : []};
    }
    function applyGeoPreset(v) {
      if (v === 'ALL') { draft.allCountries = true; draft.locations = []; draft.excludedLocations = []; }
      else if (v === 'US') { draft.allCountries = false; draft.locations = [GEO.US.id]; geoRemember({id: GEO.US.id, name: GEO.US.name, targetType: 'Country'}); }
      else if (v === 'US_CA') { draft.allCountries = false; draft.locations = [GEO.US.id, GEO.CA.id]; geoRemember({id: GEO.US.id, name: GEO.US.name, targetType: 'Country'}); geoRemember({id: GEO.CA.id, name: GEO.CA.name, targetType: 'Country'}); }
      else {
        // CUSTOM. Hold the draft's locations as they are: somebody narrowing
        // from a country has not asked to throw that country away, and the
        // chips show what is targeted either way. Open the picker, because
        // the whole point of choosing this is to then choose a place.
        draft.allCountries = false; geoCustom = true; geoModalOpen = true; geoMode = 'location';
      }
      if (v !== 'CUSTOM') geoCustom = false;
      touch(); render();
    }
    function addRadius() {
      const get = k => { const el = root.querySelector('[data-geo-radius="' + k + '"]'); return el ? String(el.value).trim() : ''; };
      const radius = get('radius'), unit = get('unit') || 'MILES', place = get('place'), country = get('country') || 'US';
      if (!radius || isNaN(Number(radius)) || !place) {
        statusText = 'A radius needs a distance and a zip code or city.'; statusError = true; statusLink = ''; render(); return;
      }
      draft.proximities.push({radius: radius, unit: unit, place: place, countryCode: country});
      statusText = ''; statusError = false; statusLink = ''; touch(); render();
    }
    // Round 154: the location modal and the asset popup are shared panels
    // (panels.js). Done, Close, Escape from anywhere and a tap on the shade
    // all close them here, and focus goes back to what opened them.
    function closeGeo() {
      geoModalOpen = false; render();
      const o = root.querySelector('[data-geo-open]'); if (o) o.focus({preventScroll: true});
    }
    function closePicker() {
      const slot = picker; picker = null; render();
      const o = [...root.querySelectorAll('[data-ap-add]')].find(x => x.dataset.slot === slot);
      if (o) o.focus({preventScroll: true});
    }
    root.addEventListener('sept:panel-close', e => {
      if (e.target.closest('.ap-panel') && picker) closePicker();
      else if (e.target.closest('.geo-modal') && geoModalOpen) closeGeo();
    });
    function handleGeoClick(e) {
      const opt = e.target.closest('[data-geo-options-toggle]'); if (opt) { geoOptionsOpen = !geoOptionsOpen; render(); return true; }
      const open = e.target.closest('[data-geo-open]'); if (open) { geoModalOpen = true; geoMode = 'location'; render(); return true; }
      const done = e.target.closest('[data-geo-done]'); if (done) { closeGeo(); return true; }
      const tab = e.target.closest('[data-geo-tab]'); if (tab) { geoMode = tab.getAttribute('value'); render(); return true; }
      const inc = e.target.closest('[data-geo-inc]'); if (inc) { const id = String(inc.dataset.id); const r = geoResults.find(x => String(x.id) === id); if (r) { geoRemember(r); if (draft.locations.indexOf(id) < 0) draft.locations.push(id); draft.excludedLocations = draft.excludedLocations.filter(x => x !== id); touch(); render(); } return true; }
      const exc = e.target.closest('[data-geo-exc]'); if (exc) { const id = String(exc.dataset.id); const r = geoResults.find(x => String(x.id) === id); if (r) { geoRemember(r); if (draft.excludedLocations.indexOf(id) < 0) draft.excludedLocations.push(id); draft.locations = draft.locations.filter(x => x !== id); touch(); render(); } return true; }
      const rem = e.target.closest('[data-geo-remove]'); if (rem) { draft.locations = draft.locations.filter(x => x !== String(rem.dataset.id)); touch(); render(); return true; }
      const unx = e.target.closest('[data-geo-unexclude]'); if (unx) { draft.excludedLocations = draft.excludedLocations.filter(x => x !== String(unx.dataset.id)); touch(); render(); return true; }
      const radd = e.target.closest('[data-geo-radius-add]'); if (radd) { addRadius(); return true; }
      const prem = e.target.closest('[data-geo-prox-remove]'); if (prem) { draft.proximities.splice(Number(prem.dataset.i), 1); touch(); render(); return true; }
      return false;
    }
    function locationPanel() {
      return `<h4>Locations</h4>${GEO.panel(geoState())}`;
    }

    function audiencePanel() {
      return listsBlock() + customAudienceBlock();
    }
    function listsBlock() {
      if (!complete('userLists')) return unavailable('userLists', 'Customer and remarketing lists');
      const lists = items('userLists');
      if (!lists.length) {
        return '<p class="pmaxv2-muted">This account has no open customer match or remarketing lists. Reading them succeeded; there are none.</p>';
      }
      const wrapped = new Set(items('audiences').map(a => String(a.name || '')));
      const size = l => {
        if (l.sizeForDisplay === null && l.sizeForSearch === null) return 'Google did not report a size for this list';
        const parts = [];
        if (l.sizeForDisplay !== null) parts.push(l.sizeForDisplay.toLocaleString() + ' for Display');
        if (l.sizeForSearch !== null) parts.push(l.sizeForSearch.toLocaleString() + ' for Search');
        return parts.join(' · ');
      };
      const rows = lists.map(l => {
        const already = wrapped.has(l.name);
        const kind = l.type === 'CRM_BASED' ? 'Customer match' : l.type === 'RULE_BASED' ? 'Remarketing rule' : l.type === 'LOGICAL' ? 'Combined list' : l.type.replace(/_/g, ' ').toLowerCase();
        return `<tr>
          <td><strong>${esc(l.name)}</strong><br><small class="pmaxv2-muted">${esc(kind)} · list ${esc(l.id)}</small></td>
          <td><small class="pmaxv2-muted">${esc(size(l))}</small></td>
          <td>${already
              ? '<small class="pmaxv2-muted">An audience of this name already exists</small>'
              : btn('Make it an audience', 'wrap-list', {cls: 'pmaxv2-mini', disabled: busy, extra: `data-list="${esc(l.id)}"`})
                + (l.readOnly ? '<br><small class="pmaxv2-muted">Read only here (a GA4 or shared list); its members cannot be edited from this account, which does not stop it being a signal.</small>' : '')}</td>
        </tr>`;
      }).join('');
      return `<h4>Customer and remarketing lists</h4>
        <p class="pmaxv2-muted">A customer match list is a <strong>user list</strong>, and Performance Max signals take an <strong>audience</strong>. They are different resources in Google Ads: Search, Display and Video target a user list directly, Performance Max cannot. Wrapping a list in an audience is what makes it selectable above; it creates an audience in the account and nothing else, and it does not copy, move or change the list.</p>
        <div class="pmaxv2-tablewrap"><table class="pmaxv2-table">
          <thead><tr><th>List</th><th>Size</th><th></th></tr></thead>
          <tbody>${rows}</tbody></table></div>`;
    }
    function customAudienceBlock() {
      /* Round 39, audiences/custom-audiences read in full: new custom
         audiences can only be created with type AUTO, members are keywords
         and URLs, and members combine with OR logic. All three facts are on
         the panel, because an operator who thinks the members intersect
         builds an audience that does not exist. */
      const keywords = caKeywords.split('\n').map(x => x.trim()).filter(Boolean);
      const urls = caUrls.split('\n').map(x => x.trim()).filter(Boolean);
      const ready = caName.trim() && (keywords.length || urls.length);
      return `<h4>Create a custom audience</h4>
        <p class="pmaxv2-muted">People whose interests or browsing match these keywords <strong>or</strong> URLs: members combine with OR logic, never AND. New custom audiences are created with type AUTO, Google's own rule ("You can only set the type of new custom audiences to AUTO"), which lets Google interpret them as interest or intent per campaign. The audience targets nothing until a campaign uses it.</p>
        <div class="pmaxv2-grid">
          <label class="pmaxv2-field">Name<input data-pm-ca="name" value="${esc(caName)}" maxlength="128"></label>
        </div>
        <div class="pmaxv2-grid">
          <label class="pmaxv2-field">Keywords, one per line<textarea data-pm-ca="keywords" rows="4">${esc(caKeywords)}</textarea></label>
          <label class="pmaxv2-field">URLs, one per line<textarea data-pm-ca="urls" rows="4" placeholder="https://">${esc(caUrls)}</textarea></label>
        </div>
        ${btn('Create custom audience', 'create-custom-audience', {cls: 'pmaxv2-mini', disabled: busy || !ready})}`;
    }
    function conversionCreateBlock() {
      if (!cvOpen) return `<h4>Conversion actions</h4><p class="pmaxv2-muted">Track a new goal in the account so this and other campaigns can optimize toward it.</p>${btn('New conversion action', 'cv-open', {cls: 'pmaxv2-mini'})}`;
      const f = cvForm;
      const sel = (name, opts, val) => `<select data-pm-cv="${name}">${opts.map(o => { const [v, l] = Array.isArray(o) ? o : [o, o.charAt(0) + o.slice(1).toLowerCase().replace(/_/g, ' ')]; return `<option value="${esc(v)}"${val === v ? ' selected' : ''}>${esc(l)}</option>`; }).join('')}</select>`;
      const msg = cvMsg ? `<div class="pmaxv2-note${cvOk ? '' : ' is-error'}">${esc(cvMsg)}</div>` : '';
      return `<h4>New conversion action</h4>
        <p class="pmaxv2-muted">Created in the account so it can start recording. A conversion action is not a paused campaign; it must be enabled to collect any data. Validate with Google first, then create.</p>
        <div class="pmaxv2-grid">
          <label class="pmaxv2-field">Name<input data-pm-cv="name" value="${esc(f.name)}" maxlength="100"></label>
          <label class="pmaxv2-field">Type${sel('type', CV_TYPES, f.type)}</label>
          <label class="pmaxv2-field">Category${sel('category', CV_CATEGORIES, f.category)}</label>
          <label class="pmaxv2-field">Counting${sel('countingType', [['ONE_PER_CLICK', 'One per click (leads)'], ['MANY_PER_CLICK', 'Many per click (sales)']], f.countingType)}</label>
          <label class="pmaxv2-field">Default value (optional)<input data-pm-cv="defaultValue" value="${esc(f.defaultValue)}" inputmode="decimal"></label>
          <label class="pmaxv2-field">View-through window (days)<input data-pm-cv="viewThroughDays" value="${esc(f.viewThroughDays)}" inputmode="numeric"></label>
        </div>
        <label class="pmaxv2-check"><input type="checkbox" data-pm-cv="alwaysUseDefault"${f.alwaysUseDefault ? ' checked' : ''}> Always use the default value for every conversion (only applies when a default value is set)</label>
        ${msg}
        <div class="pmaxv2-row">${btn('Validate with Google', 'cv-validate', {cls: 'pmaxv2-mini', disabled: busy})}${btn('Create conversion action', 'cv-create', {cls: 'pmaxv2-mini', primary: true, disabled: busy || !cvOk})}${btn('Cancel', 'cv-cancel', {cls: 'pmaxv2-mini'})}</div>`;
    }

    function groupsStep() {
      const g = active();
      return `<section aria-labelledby="pm-h-groups">
        <h3 id="pm-h-groups" class="pmaxv2-sr">Asset groups</h3>
        <div class="pmaxv2-tabs" role="group" aria-label="Asset groups">
          ${draft.groups.map((item, i) => {
            const problems = groupIssues(item).length;
            return `<button type="button" class="pmaxv2-tab${item.key === activeKey ? ' is-current' : ''}" data-pm="group" data-key="${esc(item.key)}" aria-pressed="${item.key === activeKey}">
              <span class="pmaxv2-dot ${problems ? 'is-warn' : 'is-ok'}" aria-hidden="true"></span>
              <span class="pmaxv2-tabname">${esc(item.name.trim() || 'Group ' + (i + 1))}</span>
              <span class="pmaxv2-muted" data-tabstate="${esc(item.key)}">${problems ? problems + ' to fix' : 'ready'}</span>
            </button>`;
          }).join('')}
        </div>
        <div class="pmaxv2-grouptools">
          ${btn('Add group', 'group-add', {disabled: draft.groups.length >= GROUP_MAX})}
          ${btn('Duplicate this group', 'group-duplicate', {disabled: draft.groups.length >= GROUP_MAX || !g})}
          ${btn('Rename', 'group-rename', {disabled: !g})}
          ${btn('Remove this group', 'group-remove', {danger: true, disabled: draft.groups.length <= 1})}
          <span class="pmaxv2-muted">${draft.groups.length} of ${GROUP_MAX} groups. Every keystroke is kept in the group you are in, so switching tabs never loses anything.</span>
        </div>
        ${g ? groupPanel(g) : '<p class="pmaxv2-muted">Add an asset group to continue.</p>'}
      </section>`;
    }

    // value is HTML, not text: several review rows carry a muted span inside
    // them. Every caller escapes its own interpolations before they get here.
    function row(label, value) { return `<div class="pmaxv2-row"><span>${esc(label)}</span><strong>${value}</strong></div>`; }

    /* An error the compiler emitted, pointed back at the thing that caused
       it. The compiler speaks prose, not field codes, so the only reliable
       anchor is the "<group name>: " prefix it prints itself, plus a keyword
       table for the campaign-level messages. When neither matches, NO jump
       link is offered -- sending somebody to the wrong step to fix an error
       is worse than making them read it. */
    function locate(message) {
      const text = String(message || '');
      for (const g of draft.groups) {
        const name = g.name.trim();
        if (name && text.indexOf(name + ':') === 0) return {step: 2, key: g.key};
      }
      const campaign = /budget|ceiling|date|currency|location|language|bidding|ROAS|CPA|Merchant|Feed label|paused|name changed|lifecycle/i;
      const goals = /conversion|goal|optimization setting|automation|value/i;
      if (campaign.test(text)) return {step: 0, key: null};
      if (goals.test(text)) return {step: 1, key: null};
      if (/asset group|Headline|Description|Business name|LOGO|MARKETING_IMAGE|SQUARE|search theme|audience|product|item id|Final URL/i.test(text)) return {step: 2, key: null};
      return null;
    }

    function googlePanel(google) {
      const status = (google && google.status) || 'SKIPPED';
      const text = {
        VALIDATED: 'Google Ads accepted this plan in a validate-only request. It was not created.',
        SKIPPED: 'Google was NOT asked about this plan. Only September’s compiler has seen it.',
        ERROR: 'Google Ads refused this plan.'
      }[status] || 'Google returned an unrecognised status.';
      const tone = status === 'VALIDATED' ? 'is-ok' : status === 'ERROR' ? 'is-error' : 'is-warn';
      return `<div class="pmaxv2-verdict ${tone}">
        <span class="pmaxv2-chip ${tone}">Google: ${esc(status)}</span>
        <p>${esc(text)}</p>
        ${google && google.message ? `<p class="pmaxv2-mono">${esc(google.message)}</p>` : ''}
        ${google && Array.isArray(google.fixes) && google.fixes.length ? `<ul class="pmaxv2-fixes">${google.fixes.map(f => `<li>${esc(f)}</li>`).join('')}</ul>` : ''}
      </div>`;
    }

    function reviewStep() {
      const micros = toMicros(draft.dailyBudget);
      const language = find('languages', draft.languageId);
      const locNames = draft.locations.map(id => (find('locations', id) || {}).name).filter(Boolean);
      const location = {name: locNames.join(', ') + (draft.excludedLocations.length ? ' (minus ' + draft.excludedLocations.length + ' excluded)' : '') + (draft.proximities.length ? ' + ' + draft.proximities.length + ' proximity' : '')};
      const bidLabel = (BIDDING_CHOICES.filter(c => c[0] === draft.bidding)[0] || ['', draft.bidding])[1];
      const goals = resolvedGoals();
      const local = localIssues();
      const stale = validation && validation.signature !== JSON.stringify(buildPlan());
      return `<section class="pmaxv2-panel" aria-labelledby="pm-h-review">
        <h3 id="pm-h-review">Read this back before anything is created</h3>

        ${published ? `<div class="pmaxv2-note is-ok">
          <strong>Published as ${esc(published.status || 'APPLIED')}. The campaign exists in Google Ads and it is PAUSED.</strong>
          <p>Nothing serves until somebody enables it in Google Ads.</p>
          ${Array.isArray(published.resourceNames) && published.resourceNames.length ? `<p class="pmaxv2-muted">Created resources:</p><ul class="pmaxv2-mono pmaxv2-list">${published.resourceNames.map(x => `<li>${esc(x)}</li>`).join('')}</ul>` : ''}
          ${published.changeLogLine ? `<p class="pmaxv2-muted">Change log:</p><p class="pmaxv2-mono">${esc(published.changeLogLine)}</p>` : ''}
        </div>` : ''}

        <h4>Campaign</h4>
        ${row('Name', esc(draft.name.trim() || 'Not named'))}
        ${row('Account', esc(ctx.clientSlug || '') + ' · ' + esc(ctx.customerId || ''))}
        ${row(draft.budgetType === 'TOTAL' ? 'Total budget' : 'Daily budget', micros ? esc(money(microsToUnits(micros))) + (draft.budgetType === 'TOTAL' ? ' total' : ' a day') : 'Not set')}
        ${row('Runs', esc(draft.startDate || 'no start date') + (draft.endDate ? ' to ' + esc(draft.endDate) : ' until paused') + (ctx.timezone ? ' <span class="pmaxv2-muted">(' + esc(ctx.timezone) + ')</span>' : ''))}
        ${row('Location', esc(location ? location.name : 'Not selected'))}
        ${row('Language', esc(language ? language.name : 'Not selected'))}
        ${row('Customer acquisition', esc({STANDARD: 'All customers', NEW_CUSTOMER_ONLY: 'New customers only', BID_HIGHER_FOR_NEW: 'Bid higher for new customers'}[draft.lifecycleMode || 'STANDARD']) + (draft.lifecycleMode !== 'STANDARD' && toMicros(draft.newCustomerValue) ? ' · new customer value ' + esc(money(microsToUnits(toMicros(draft.newCustomerValue)))) : ''))}
        ${row('Bidding', esc(bidLabel) + (draft.bidding === 'TARGET_CPA' && toMicros(draft.targetCpa) ? ' at ' + esc(money(microsToUnits(toMicros(draft.targetCpa)))) + ' per conversion' : '') + (draft.bidding === 'TARGET_ROAS' && draft.targetRoasPercent ? ' at ' + esc(draft.targetRoasPercent) + '% return' : ''))}
        ${row('Products', draft.merchantId ? 'Merchant ' + esc(draft.merchantId) + ' · feed label ' + esc(draft.feedLabel || 'not set') : 'No product feed')}
        ${row('Created as', 'PAUSED, so nothing serves until somebody enables it')}

        <h4>Goal decision</h4>
        ${draft.goalMode === 'ACCOUNT_DEFAULT' ? `<div class="pmaxv2-note">
          <strong>This campaign will follow whatever the account’s primary goals are at serve time.</strong>
          <p>That set is not written by this plan and it can change after this approval. What is primary today is listed below as information, not as a guarantee.</p>
        </div>` : `<div class="pmaxv2-note">
          <strong>This campaign is pinned to an exact set of ${goals.length} conversion action${goals.length === 1 ? '' : 's'}.</strong>
          <p>Every standard account goal is switched off for this campaign${complete('standardGoals') ? ' (' + items('standardGoals').length + ' of them)' : ''}, so the set cannot widen through inherited account goals.</p>
        </div>`}
        ${goals.length ? `<ul class="pmaxv2-list">${goals.map(a => `<li><strong>${esc(a.name)}</strong> <span class="pmaxv2-muted">${esc(a.category)} · ${esc(a.origin)}</span>${a.valueVerified === true ? `<span class="pmaxv2-chip is-ok">${a.valueEvidence === 'recorded' ? 'values recorded' : 'values verified'}</span>` : '<span class="pmaxv2-chip is-warn">no verified values</span>'}</li>`).join('')}</ul>`
          : '<p class="pmaxv2-warn">No conversion action is resolved for this campaign.</p>'}

        <h4>Asset optimization</h4>
        <ul class="pmaxv2-list">${AUTOMATION_FIELDS.map(([key, label]) => `<li><strong>${esc(label)}</strong>: ${draft.automation[key] ? '<span class="pmaxv2-chip is-accent">On</span>' : '<span class="pmaxv2-chip">Off</span>'}${key === 'finalUrlExpansion' && draft.automation[key] ? '<span class="pmaxv2-warn">Google may send traffic to pages on your site that nobody chose here.</span>' : ''}</li>`).join('')}</ul>

        <h4>Asset groups (${draft.groups.length})</h4>
        ${draft.groups.map((g, i) => {
          const problems = groupIssues(g);
          return `<article class="pmaxv2-reviewgroup">
            <header><strong>${esc(g.name.trim() || 'Group ' + (i + 1))}</strong>
            <span class="pmaxv2-chip ${problems.length ? 'is-warn' : 'is-ok'}">${problems.length ? problems.length + ' to fix' : 'no local problems'}</span>
            ${btn('Open', 'jump', {cls: 'pmaxv2-mini', extra: `data-step="2" data-key="${esc(g.key)}"`})}</header>
            <p class="pmaxv2-mono">${esc(g.finalUrl.trim() || 'no final URL')}</p>
            <p class="pmaxv2-muted">${TEXT_ORDER.map(role => cleanList(g.copy[role]).length + ' ' + TEXT_RULES[role].label.toLowerCase()).join(' · ')}</p>
            <p class="pmaxv2-muted">${IMAGE_ORDER.map(role => roleCount(g, role) + ' ' + IMAGE_RULES[role].label.toLowerCase() + (roleCount(g, role) === 1 ? '' : 's')).join(' · ')} · ${roleCount(g, 'YOUTUBE_VIDEO')} video${roleCount(g, 'YOUTUBE_VIDEO') === 1 ? '' : 's'}</p>
            <p class="pmaxv2-muted">${cleanList(g.themes).length} search theme${cleanList(g.themes).length === 1 ? '' : 's'} · ${g.audienceId ? 'audience signal: ' + esc((find('audiences', g.audienceId) || {name: g.audienceId}).name) : 'no audience signal'}${draft.merchantId ? ' · ' + (g.productMode === 'ALL' ? 'all products' + (g.confirmedAll ? ' (confirmed)' : ' (NOT confirmed)') : itemIdsOf(g).length + ' item IDs') : ''}</p>
          </article>`;
        }).join('')}

        <h4>Validation</h4>
        ${local.length ? `<div class="pmaxv2-note is-warn"><strong>${local.length} thing${local.length === 1 ? '' : 's'} this page can already see.</strong> These are our checks, not a verdict from the server.
          <ul>${local.slice(0, 12).map(x => `<li>${esc(x.message)} ${btn('Fix', 'jump', {cls: 'pmaxv2-mini', extra: `data-step="${x.step}"${x.groupKey ? ' data-key="' + esc(x.groupKey) + '"' : ''}`})}</li>`).join('')}</ul>
          ${local.length > 12 ? `<p class="pmaxv2-muted">and ${local.length - 12} more.</p>` : ''}</div>` : '<p class="pmaxv2-muted">This page’s own checks found nothing. That is not the same as the server accepting the plan.</p>'}

        <div class="pmaxv2-actionbar">
          ${btn('Validate this plan', 'validate', {primary: !validation, disabled: busy})}
          ${btn('Save draft now', 'save', {disabled: busy || !!published})}
        </div>

        ${validation ? `
          ${stale ? '<div class="pmaxv2-note is-warn">The plan changed after this result was produced. Validate again before approving.</div>' : ''}
          <div class="pmaxv2-verdict ${validation.ok ? 'is-ok' : 'is-error'}">
            <span class="pmaxv2-chip ${validation.ok ? 'is-ok' : 'is-error'}">September compiler: ${validation.ok ? 'COMPILES' : 'REFUSED'}</span>
            <p>${validation.ok ? 'The plan compiles to ' + esc(String(validation.operationCount || 0)) + ' atomic operations (budget 1,000). Nothing has been sent to Google by this step.' : 'The compiler refused this plan. Nothing was sent anywhere.'}</p>
          </div>
          ${googlePanel(validation.google)}
          ${Array.isArray(validation.errors) && validation.errors.length ? `<div class="pmaxv2-note is-error"><strong>What the server refused:</strong><ul>${validation.errors.map(message => {
            const place = locate(message);
            return `<li>${esc(message)}${place ? ' ' + btn('Go there', 'jump', {cls: 'pmaxv2-mini', extra: `data-step="${place.step}"${place.key ? ' data-key="' + esc(place.key) + '"' : ''}`}) : ''}</li>`;
          }).join('')}</ul></div>` : ''}
          ${validation.fingerprint ? `<details class="pmaxv2-details"><summary>Approval fingerprint</summary>
            <div class="pmaxv2-mono">${Object.keys(validation.fingerprint).map(k => esc(k) + ': ' + esc(typeof validation.fingerprint[k] === 'object' ? JSON.stringify(validation.fingerprint[k]) : String(validation.fingerprint[k]))).join('<br>')}</div>
            <p class="pmaxv2-muted">conversionActionsPinned tells you whether any operation actually writes that goal set. In account default mode it does not.</p></details>` : ''}
        ` : ''}

        ${validation && validation.ok && !stale && !published ? `<div class="pmaxv2-actionbar">
          ${btn(approval ? 'Approved' : 'Approve this exact plan', 'approve', {primary: !approval, disabled: busy || !!approval || (validation.google && validation.google.status === 'ERROR')})}
        </div>` : ''}

        ${approval ? `<div class="pmaxv2-note is-ok">
          <strong>Approved.</strong> ${approval.expiresAt ? 'This approval expires at <span class="pmaxv2-mono">' + esc(approval.expiresAt) + '</span>.' : ''}
          ${approval.summary ? `<div class="pmaxv2-mono">${Object.keys(approval.summary).map(k => esc(k) + ': ' + esc(typeof approval.summary[k] === 'object' ? JSON.stringify(approval.summary[k]) : String(approval.summary[k]))).join('<br>')}</div>` : ''}
          <p>Publishing sends only the approval token. The plan on this page cannot be changed into the published campaign without approving again.</p>
        </div>
        <div class="pmaxv2-actionbar">${btn('Publish as a PAUSED campaign', 'publish', {primary: true, disabled: busy || !!published})}</div>` : ''}
      </section>`;
    }

    function render() {
      // Keep the caret where it was: a structural re-render (adding a
      // headline row, switching a toggle) must not throw the operator out of
      // the field they were typing in.
      const focused = document.activeElement;
      const key = focused && root.contains(focused) ? focused.getAttribute('data-k') : null;
      const caret = key && typeof focused.selectionStart === 'number' ? [focused.selectionStart, focused.selectionEnd] : null;
      const body = step === 0 ? campaignStep() : step === 1 ? goalsStep() : step === 2 ? groupsStep() : reviewStep();
      root.innerHTML = `<div class="pmaxv2">
        <header class="pmaxv2-head">
          <div><small>SEPTEMBER / GOOGLE ADS · PERFORMANCE MAX</small>
          <h2>Build a Performance Max campaign</h2>
          <small class="pmaxv2-muted">${esc(ctx.clientSlug || '')} · account ${esc(ctx.customerId || '')} · ${esc(ctx.currency || '')} · context revision ${esc(String(ctx.contextRevision ?? ''))}${ctx.apiVersion ? ' · API ' + esc(ctx.apiVersion) : ''}</small></div>
          <div class="pmaxv2-headtools">${btn('Refresh account data', 'retry-context', {disabled: busy})}</div>
        </header>
        ${rail()}
        <div class="pmaxv2-body">${body}</div>
        <footer class="pmaxv2-foot">
          <div class="pmaxv2-muted" data-save>${esc(saveState)}</div>
          <div class="pmaxv2-footbtns">
            ${btn('Back', 'back', {disabled: step === 0})}
            ${btn(step === 3 ? 'Review' : 'Continue', 'next', {primary: true, disabled: step === 3})}
          </div>
        </footer>
        <p class="pmaxv2-status${statusError ? ' is-error' : ''}" role="status" aria-live="polite" data-status>${statusHtml()}</p>
      </div>${pickerOverlay()}`;
      // Textareas carry their value as content, so they are filled after the
      // markup is in the DOM rather than interpolated into it.
      const itemBox = root.querySelector('[data-bind="itemIds"]');
      if (itemBox) itemBox.value = active() ? active().itemIdsText : '';
      if (key) {
        const el = root.querySelector('[data-k="' + (global.CSS && CSS.escape ? CSS.escape(key) : key) + '"]');
        if (el) {
          el.focus({preventScroll: true});
          if (caret && el.setSelectionRange) { try { el.setSelectionRange(caret[0], caret[1]); } catch (e) { /* not a text input any more */ } }
        }
      }
    }

    /* Live feedback for keystrokes. A full re-render per character would be
       both slow and focus-hostile, so the counters, chips and the budget note
       are updated in place instead. */
    function refreshLive() {
      root.querySelectorAll('.pmaxv2-line').forEach(line => {
        const el = line.querySelector('input,textarea'), count = line.querySelector('[data-count]');
        if (!el || !count) return;
        const n = glyphs(el.value), max = Number(count.dataset.max);
        count.textContent = n + '/' + max;
        count.classList.toggle('is-over', n > max);
      });
      const g = active();
      if (g) {
        root.querySelectorAll('[data-copycount]').forEach(chip => {
          const rule = TEXT_RULES[chip.dataset.copycount], used = cleanList(g.copy[chip.dataset.copycount]).length;
          chip.textContent = used + ' of ' + rule.min + '–' + rule.max;
          chip.classList.toggle('is-ok', used >= rule.min && used <= rule.max);
          chip.classList.toggle('is-warn', !(used >= rule.min && used <= rule.max));
        });
        const state = root.querySelector('[data-groupstate]'), problems = groupIssues(g).length;
        if (state) { state.textContent = problems ? problems + ' to fix' : 'Ready for validation'; state.classList.toggle('is-ok', !problems); state.classList.toggle('is-warn', !!problems); }
        const itemCount = root.querySelector('[data-itemcount]');
        if (itemCount) itemCount.textContent = String(itemIdsOf(g).length);
      }
      draft.groups.forEach(item => {
        const tab = root.querySelector('[data-tabstate="' + (global.CSS && CSS.escape ? CSS.escape(item.key) : item.key) + '"]');
        if (tab) { const n = groupIssues(item).length; tab.textContent = n ? n + ' to fix' : 'ready'; }
      });
      const note = root.querySelector('[data-budget-note]');
      if (note) {
        const micros = toMicros(draft.dailyBudget), total = draft.budgetType === 'TOTAL';
        note.classList.remove('is-error', 'is-ok');
        if (!draft.dailyBudget.trim()) note.textContent = total ? 'A total amount spent over the campaign window.' : 'An average amount per day.';
        else if (!micros) { note.textContent = 'Enter a positive decimal amount, for example 50.00.'; note.classList.add('is-error'); }
        else { note.textContent = total ? money(microsToUnits(micros)) + ' total over the campaign.' : money(microsToUnits(micros)) + ' a day · about ' + money(microsToUnits(micros) * 30.4) + ' over a 30.4-day month.'; note.classList.add('is-ok'); }
      }
      const all = localIssues();
      root.querySelectorAll('[data-stepnote]').forEach(el => {
        const i = Number(el.dataset.stepnote), n = i < 3 ? all.filter(x => x.step === i).length : all.length;
        el.textContent = n ? n + ' to fix' : (i === 3 ? 'Nothing outstanding' : 'Complete');
        el.closest('.pmaxv2-step').classList.toggle('is-done', !n);
      });
    }

    /* ---- binding ------------------------------------------------------ */

    function setBound(path, value) {
      const g = active();
      if (path.indexOf('copy:') === 0) { const [, role, i] = path.split(':'); g.copy[role][Number(i)] = value; return; }
      if (path.indexOf('theme:') === 0) { g.themes[Number(path.split(':')[1])] = value; return; }
      if (path === 'itemIds') { g.itemIdsText = value; return; }
      if (path.indexOf('group.') === 0) { g[path.slice(6)] = value; return; }
      draft[path] = value;
    }

    root.addEventListener('input', e => {
      if (e.target.hasAttribute && e.target.hasAttribute('data-geo-q')) { geoQuery = e.target.value; runGeoSearch(); return; }
      if (e.target.dataset && e.target.dataset.pmCa) {
        const which = e.target.dataset.pmCa;
        if (which === 'name') caName = e.target.value;
        if (which === 'keywords') caKeywords = e.target.value;
        if (which === 'urls') caUrls = e.target.value;
        const gate = root.querySelector('[data-pm=create-custom-audience]');
        if (gate) gate.disabled = busy || !(caName.trim() && (caKeywords.trim() || caUrls.trim()));
        return;
      }
      if (e.target.dataset && e.target.dataset.genPick !== undefined) {
        if (gen && gen.items[Number(e.target.dataset.genPick)]) gen.items[Number(e.target.dataset.genPick)].checked = e.target.checked;
        const add = root.querySelector('[data-pm=gen-add]');
        const picked = gen ? gen.items.filter(x => x.checked).length : 0;
        if (add) { add.disabled = !picked; add.textContent = 'Add ' + picked + ' selected'; }
        return;
      }
      if (e.target.dataset && e.target.dataset.pmCv) {
        const k = e.target.dataset.pmCv;
        cvForm[k] = e.target.type === 'checkbox' ? e.target.checked : e.target.value;
        cvOk = false;
        const gate = root.querySelector('[data-pm=cv-create]');
        if (gate) gate.disabled = true;
        return;
      }
      if (e.target.hasAttribute && e.target.hasAttribute('data-ap-q')) {
        assetQuery = e.target.value;
        repaintPicker();
        const q = root.querySelector('[data-ap-q]');
        if (q) { const v = q.value; q.focus(); try { q.setSelectionRange(v.length, v.length); } catch (_) {} }
        return;
      }
      const el = e.target.closest('[data-bind]');
      if (el) { setBound(el.getAttribute('data-bind'), el.value); touch(); refreshLive(); return; }
    });

    root.addEventListener('change', e => {
      const el = e.target;
      // Only selects re-render here: a text input also fires change on blur,
      // and re-rendering the whole step on every blur is both wasteful and
      // jumpy. Text is already live through the input listener.
      if (el.matches('select[data-bind]')) { setBound(el.getAttribute('data-bind'), el.value); touch(); render(); return; }
      if (el.matches('select[data-saved-copy]')) {
        const role = el.getAttribute('data-saved-copy'), val = el.value;
        if (val) {
          const g = active(), arr = g.copy[role], rule = TEXT_RULES[role];
          const empty = arr.findIndex(x => !String(x || '').trim());
          if (empty >= 0) arr[empty] = val;
          else if (arr.length < rule.max) arr.push(val);
          else arr[arr.length - 1] = val;
          touch(); render();
        }
        return;
      }
      if (el.hasAttribute('data-geo-preset')) { applyGeoPreset(el.value); return; }
      if (el.hasAttribute('data-geo-presence')) { draft.geoTargetType = el.value; touch(); return; }
      if (el.dataset.actionId) {
        const id = String(el.dataset.actionId);
        draft.conversionActionIds = el.checked
          ? [...new Set([...draft.conversionActionIds, id])]
          : draft.conversionActionIds.filter(x => x !== id);
        touch(); render(); return;
      }
      if (el.dataset.pmCv) { cvForm[el.dataset.pmCv] = el.type === 'checkbox' ? el.checked : el.value; cvOk = false; return; }
      if (el.dataset.auto) { draft.automation[el.dataset.auto] = el.checked; touch(); render(); return; }
      if (el.hasAttribute('data-confirm-all')) { active().confirmedAll = el.checked; touch(); render(); return; }
      if (el.hasAttribute('data-ap-upload')) {
        const files = el.files; el.value = '';
        uploadImages(files, picker); return;
      }
    });

    root.addEventListener('click', async e => {
      // The shared asset picker (same as Demand Gen): open a role's popup,
      // drop a chosen asset, toggle one, or close. An asset can hold two
      // roles, so it is added once per role's popup.
      const apAdd = e.target.closest('[data-ap-add]');
      if (apAdd) { if (apAdd.disabled) return; picker = apAdd.dataset.slot; assetQuery = ''; render(); return; }
      const apRm = e.target.closest('[data-ap-remove]');
      if (apRm) {
        const g = active(), role = apRm.dataset.slot, id = String(apRm.dataset.id);
        if (g) { g.assets = g.assets.filter(a => !(String(a.id) === id && a.role === role)); touch(); render(); }
        return;
      }
      const apTog = e.target.closest('[data-ap-toggle]');
      if (apTog) {
        if (apTog.disabled || !picker) return;
        const g = active(); if (!g) return;
        const id = String(apTog.dataset.id), role = picker;
        if (hasAsset(g, id, role)) { g.assets = g.assets.filter(a => !(String(a.id) === id && a.role === role)); }
        else {
          const m = roleMeta(role);
          if (m.max && roleCount(g, role) >= m.max) return;
          if (roleProblem(find('assets', id), role)) return;
          g.assets = [...g.assets, {id, role}];
        }
        touch(); repaintPicker(); return;
      }
      const apDone = e.target.closest('[data-ap-done]');
      if (apDone) { closePicker(); return; }

      // The shared location picker (same as the standard builders).
      if (handleGeoClick(e)) return;

      const b = e.target.closest('[data-pm]');
      if (!b || b.disabled) return;
      const action = b.dataset.pm;
      if (busy && ['validate', 'approve', 'publish', 'retry-context', 'save', 'wrap-list', 'create-custom-audience', 'cv-validate', 'cv-create', 'gen'].indexOf(action) >= 0) return;
      try {
        if (action === 'step') step = Number(b.dataset.step);
        if (action === 'next') step = Math.min(3, step + 1);
        if (action === 'back') step = Math.max(0, step - 1);
        if (action === 'jump') { step = Number(b.dataset.step); if (b.dataset.key) activeKey = b.dataset.key; }
        if (action === 'bidding') {
          draft.bidding = b.dataset.value;
          // The compiler refuses a plan that still carries the target of a
          // strategy it is not using, so the inactive one is cleared here
          // rather than merely hidden.
          if (draft.bidding !== 'TARGET_CPA') draft.targetCpa = '';
          if (draft.bidding !== 'TARGET_ROAS') draft.targetRoasPercent = '';
          touch();
        }
        if (action === 'goalmode') { draft.goalMode = b.dataset.value; touch(); }
        if (action === 'group') activeKey = b.dataset.key;
        if (action === 'group-add') { const g = blankGroup(); draft.groups.push(g); activeKey = g.key; touch(); }
        if (action === 'group-duplicate') {
          const g = active();
          if (g) {
            const copy = JSON.parse(JSON.stringify(g));
            copy.key = uid();
            copy.name = (g.name.trim() || 'Group') + ' copy';
            draft.groups.push(copy); activeKey = copy.key; touch();
          }
        }
        if (action === 'group-remove') {
          if (draft.groups.length > 1) {
            const i = draft.groups.findIndex(g => g.key === activeKey);
            draft.groups = draft.groups.filter(g => g.key !== activeKey);
            activeKey = (draft.groups[Math.max(0, i - 1)] || draft.groups[0]).key;
            touch();
          }
        }
        if (action === 'group-rename') { render(); root.querySelector('[data-k="group.name"]')?.focus(); return; }
        if (action === 'gen') return runGenerate(b.dataset.role);
        if (action === 'gen-close') { gen = null; }
        if (action === 'gen-add') {
          const role = b.dataset.role, g = active(), rule = TEXT_RULES[role];
          const chosen = gen && gen.role === role ? gen.items.filter(x => x.checked).map(x => x.text) : [];
          let added = 0;
          chosen.forEach(text => {
            const empty = g.copy[role].findIndex(v => !String(v || '').trim());
            if (empty >= 0) { g.copy[role][empty] = text; added++; }
            else if (g.copy[role].length < rule.max) { g.copy[role].push(text); added++; }
          });
          gen = null; touch();
          const left = chosen.length - added;
          say(added + ' ' + (added === 1 ? rule.one.toLowerCase() : rule.label.toLowerCase()) + ' added to ' + g.name + '.'
              + (left ? ' ' + left + ' did not fit: the group already holds the maximum ' + rule.max + '.' : ''), !!left);
        }
        if (action === 'copy-add') { const rule = TEXT_RULES[b.dataset.role], g = active(); if (g.copy[b.dataset.role].length < rule.max) g.copy[b.dataset.role].push(''); touch(); }
        if (action === 'copy-remove') { const g = active(), role = b.dataset.role; if (g.copy[role].length > 1) g.copy[role].splice(Number(b.dataset.index), 1); touch(); }
        if (action === 'theme-add') { const g = active(); if (g.themes.length < THEME_MAX) g.themes.push(''); touch(); }
        if (action === 'wrap-list') return runWrapList(b.dataset.list);
        if (action === 'create-custom-audience') return runCustomAudience();
        if (action === 'cv-open') { cvOpen = true; cvMsg = ''; cvOk = false; }
        if (action === 'cv-cancel') { cvOpen = false; cvReset(); }
        if (action === 'cv-validate' || action === 'cv-create') return runConversionAction(action === 'cv-create');
        if (action === 'theme-remove') { const g = active(); g.themes.splice(Number(b.dataset.index), 1); if (!g.themes.length) g.themes.push(''); touch(); }
        if (action === 'budgettype') { draft.budgetType = b.dataset.value; touch(); render(); return; }
        if (action === 'products') { active().productMode = b.dataset.value; touch(); }
        if (action === 'retry-context') return await refreshContext();
        if (action === 'save') { busy = true; render(); say('Saving draft…'); try { await saveNow(); say('Draft saved on the server.'); } finally { busy = false; } render(); return; }
        if (action === 'validate') return await runValidate();
        if (action === 'approve') return await runApprove();
        if (action === 'publish') return await runPublish();
        render();
      } catch (err) {
        busy = false;
        render();
        say(err.message, true);
      }
    });

    /* ---- server round trips ------------------------------------------- */

    async function runWrapList(userListId) {
      const list = find('userLists', userListId);
      if (!list) { say('That list is no longer in this account. Refresh the account data.', true); return; }
      busy = true; render(); say('Creating an audience from “' + list.name + '”…');
      try {
        const out = await service.wrapUserList(String(userListId));
        busy = false;
        // The account read is what proves it exists, not the response. A
        // created audience that the next context read cannot see is not a
        // thing anybody should be able to select.
        await refreshContext();
        const made = find('audiences', String((out && out.audienceId) || ''));
        say(made ? 'Created the audience “' + made.name + '”. It is selectable as a signal above.'
                 : 'Google accepted the audience, and the account re-read has not listed it yet. Refresh the account data in a moment.', !made);
      } catch (err) {
        busy = false; render(); say(err.unread ? err.message : 'The audience was not created: ' + err.message, true, err.lostUrl);
      }
    }

    async function runCustomAudience() {
      const keywords = caKeywords.split('\n').map(x => x.trim()).filter(Boolean).map(v => ({type: 'KEYWORD', value: v}));
      const urls = caUrls.split('\n').map(x => x.trim()).filter(Boolean).map(v => ({type: 'URL', value: v}));
      busy = true; render(); say('Creating the custom audience "' + caName.trim() + '"…');
      try {
        const out = await service.createCustomAudience(caName.trim(), keywords.concat(urls));
        busy = false; caName = ''; caKeywords = ''; caUrls = '';
        if (out.wrapError) { render(); say(out.wrapError, true, lostLink(out.lostUrl)); return; }
        // Round 104: the account read is what proves the signal exists.
        // When it does, it goes straight onto the active asset group so
        // "create" ends with the audience in use, not merely in the account.
        await refreshContext();
        const made = find('audiences', String(out.audienceId || ''));
        if (made) { const g = active(); if (g && !g.audienceId) { g.audienceId = String(made.id); touch(); } }
        render();
        say(made ? 'Created the custom audience "' + out.name + '" with ' + out.memberCount + ' members and set it as the signal on this asset group.'
                 : 'Created the custom audience "' + out.name + '"; Google accepted the signal wrap and the account re-read has not listed it yet. Refresh the account data in a moment.', !made);
      } catch (err) {
        busy = false; render(); say(err.unread ? err.message : 'The custom audience was not created: ' + err.message, true, err.lostUrl);
      }
    }

    async function runConversionAction(confirm) {
      busy = true; render(); say(confirm ? 'Creating the conversion action…' : 'Validating with Google…');
      try {
        const out = await service.createConversionAction({...cvForm, confirm});
        cvMsg = out.message || ''; cvOk = !!out.ok && out.stage !== 'blocked';
        if (out.stage === 'created') {
          if (out.conversionActions && typeof out.conversionActions === 'object') ctx.conversionActions = out.conversionActions;
          cvOpen = false; cvReset();
        }
        busy = false; render(); say(cvMsg || 'Done.', !cvOk);
      } catch (err) {
        busy = false; cvMsg = err.message; cvOk = false; render(); say(err.unread ? err.message : 'The conversion action was not created: ' + err.message, true);
      }
    }

    async function refreshContext() {
      busy = true; render(); say('Re-reading the account…');
      try {
        const next = await service.context();
        if (!next || typeof next !== 'object') throw new Error('The account read returned nothing this page could use.');
        const changed = String(next.contextRevision) !== String(ctx.contextRevision);
        ctx = next;
        if (changed) {
          // A new context revision is a different plan identity as far as the
          // compiler is concerned, so any validation or approval bound to the
          // old one is dead and must not stay on screen looking alive.
          validation = null; approval = null;
        }
        if (!draft.startDate && ctx.accountToday) draft.startDate = ctx.accountToday;
        busy = false; render();
        const broken = ['locations', 'languages', 'conversionActions', 'standardGoals', 'assets', 'audiences', 'userLists', 'merchants'].filter(n => !complete(n));
        say(broken.length ? 'Account re-read. Still unavailable: ' + broken.join(', ') + '.' : 'Account re-read. Every catalog came back complete.' + (changed ? ' The context revision changed, so validate again.' : ''), broken.length > 0);
      } catch (err) {
        busy = false; render(); say(err.unread ? err.message : 'The account could not be re-read: ' + err.message, true);
      }
    }

    async function runValidate() {
      busy = true; render(); say('Validating on the server…');
      try {
        const plan = buildPlan();
        const result = await service.validate(plan);
        validation = {...result, signature: JSON.stringify(plan)};
        approval = null;
        busy = false; render();
        say(result.ok ? 'The compiler accepted this plan. Read the Google line separately.' : 'The compiler refused this plan. Nothing was sent to Google Ads.', !result.ok);
      } catch (err) {
        busy = false; validation = null; render(); say(err.unread ? err.message : 'Validation could not be completed: ' + err.message, true);
      }
    }

    async function runApprove() {
      busy = true; render(); say('Requesting approval…');
      try {
        const plan = buildPlan();
        if (!validation || validation.signature !== JSON.stringify(plan)) throw new Error('The plan changed since it was validated. Validate it again first.');
        const result = await service.approve(plan);
        if (!result || !result.token) throw new Error('The server did not return an approval token.');
        approval = result;
        busy = false; render(); say('Approved. Publishing will send only this approval token.');
      } catch (err) {
        busy = false; approval = null; render(); say(err.unread ? err.message : 'Approval failed: ' + err.message, true);
      }
    }

    async function runPublish() {
      if (!approval || !approval.token) { say('Approve the plan before publishing.', true); return; }
      busy = true; render(); say('Publishing the paused campaign…');
      try {
        const result = await service.publish(approval.token);
        published = result || {status: 'APPLIED'};
        approval = null; validation = null; step = 3;
        busy = false; render();
        const lc = result && result.lifecycle;
        if (lc && lc.status === 'FAILED') say('Created in Google Ads as PAUSED, but the customer acquisition goal was NOT applied: ' + lc.message + ' Do not enable it as a new customer campaign until that is fixed in Google Ads.', true);
        else say('Created in Google Ads as PAUSED.' + (lc && lc.message ? ' ' + lc.message : '') + ' Nothing serves until somebody enables it.');
      } catch (err) {
        busy = false; render(); say(err.unread ? err.message : 'Publish failed: ' + err.message, true);
      }
    }

    /* ---- start -------------------------------------------------------- */

    if (payload.draft) fromPlan(payload.draft);
    if (!activeKey) activeKey = draft.groups[0].key;
    render();
    if (statusText) say(statusText, statusError, statusLink);
    return {getPlan: buildPlan};
  }

  function boot() {
    const root = document.getElementById('pmax-root');
    const data = document.getElementById('pmax-data');
    if (!root || !data) return;
    let payload;
    try { payload = JSON.parse(data.textContent); }
    catch (e) {
      root.innerHTML = '<div class="pmaxv2"><p class="pmaxv2-status is-error">The campaign builder could not read its own configuration from the page (' + esc(e.message) + '). Reload; if it keeps happening the page was rendered wrong and no campaign should be built from it.</p></div>';
      return;
    }
    try { mount(root, payload); }
    catch (e) {
      root.innerHTML = '<div class="pmaxv2"><p class="pmaxv2-status is-error">The campaign builder did not start: ' + esc(e.message) + '</p></div>';
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();

  global.SeptemberPmaxV2 = {mount};
})(window);
