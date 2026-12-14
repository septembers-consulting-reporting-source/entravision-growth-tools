/* September, Demand Gen, Shopping and Display builders (round 39).
   One schema-driven wizard, mounted inside the Create campaign popup the
   same way the Performance Max builder is: the dialog owns the chrome,
   this module owns everything inside its host element.

   The compiler of record is portal/standard_plans.py. Everything checked
   here is a convenience copy so the operator hears about a problem while
   typing; the server re-checks all of it and Google is the only party
   whose validation counts as Google's. Two verdicts, never merged.

   Round 48 (Jefe): these types publish, on the same gate as Search and
   Performance Max. Validate asks Google; approve binds this exact campaign
   after Google validated it; publish recompiles, compares and sends, and
   only when the service write switch and the client opt-in both allow it.
   Nothing is created until publish, and every campaign is created PAUSED. */
(function (global) {
  'use strict';

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const uid = () => 'k' + Math.random().toString(36).slice(2, 10);
  const linesOf = t => String(t || '').split('\n').map(x => x.trim()).filter(Boolean);

  const BIDDING = {
    DEMAND_GEN: [['MAXIMIZE_CONVERSIONS', 'Maximize conversions'],
                 ['TARGET_CPA', 'Target CPA'],
                 ['MAXIMIZE_CLICKS', 'Maximize clicks'],
                 ['TARGET_ROAS', 'Target ROAS']],
    SHOPPING:   [['MANUAL_CPC', 'Manual CPC'],
                 ['MAXIMIZE_CLICKS', 'Maximize clicks'],
                 ['TARGET_ROAS', 'Target ROAS']],
    DISPLAY:    [['MAXIMIZE_CONVERSIONS', 'Maximize conversions'],
                 ['TARGET_CPA', 'Target CPA'],
                 ['MANUAL_CPC', 'Manual CPC']]
  };
  const CHANNELS = [['gmail', 'Gmail'], ['discover', 'Discover'], ['display', 'Display'],
                    ['youtubeInFeed', 'YouTube in feed'], ['youtubeInStream', 'YouTube in stream'],
                    ['youtubeShorts', 'YouTube Shorts']];
  const TYPE_LABEL = {DEMAND_GEN: 'Demand Gen', SHOPPING: 'Shopping', DISPLAY: 'Display'};
  const BUNDLE_MAX = 1000 * 1000;

  /* The HTML5 gate is Google's, quoted so nobody burns an afternoon on a
     validate error this page could have explained up front. */
  const HTML5_GATE = 'Google gates HTML5 display ads by account: the account '
    + 'uses AMPHTML ads, or "The account has spent more than $9000 USD, and '
    + 'is more than 90 days old", or it has been allowlisted. If this account '
    + 'clears none of those, Google will refuse the ad at validation and that '
    + 'refusal is about the account, not this campaign.';

  /* Round 923: an answer that is not JSON (a server error page, or the sign in page after a session
     ended) shows a plain sentence, never null or the browser's parse error. A write never claims
     nothing changed. */
  const READ_LOST = 'This could not be read just now. Try again in a minute.';
  const WRITE_LOST = 'The answer could not be read. Reload the page to check before you try again.';
  async function readAnswer(r, write) {
    let payload; try { payload = await r.json(); } catch (e) { payload = undefined; }
    if (payload === undefined) throw Object.assign(new Error(write ? WRITE_LOST : READ_LOST), {unread: true});
    return payload;
  }

  function api(base, csrf) {
    return {
      async post(path, body) {
        const r = await fetch(base + path, {
          method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', Accept: 'application/json',
                    'X-CSRF-Token': csrf},
          body: JSON.stringify(body || {})
        });
        const payload = await readAnswer(r, true);
        if (!r.ok) throw new Error((payload && (payload.error || payload.message))
          || ('September returned HTTP ' + r.status + '.'));
        return payload;
      },
      // Round 64. Two sibling doors, both already guarded and audited: the
      // library upload under /studio and the Google push under /creative.
      // The client root is derived from this builder's own base
      // (/c/<slug>/std/<type>) rather than rebuilt from the slug.
      async upload(file, role) {
        const clientRoot = base.replace(/\/std\/[^/]+$/, '');
        const form = new FormData();
        form.append('file', file);
        // The library's filing label. A Google image asset carries no role
        // until a campaign links it, so an unfamiliar slot files as a
        // marketing image instead of failing the upload.
        form.append('role', role === 'LOGO' || role === 'SQUARE_MARKETING_IMAGE' ? role : 'MARKETING_IMAGE');
        // No Content-Type here on purpose: the browser must set the
        // multipart boundary itself.
        const r = await fetch(clientRoot + '/studio/media', {
          method: 'POST', credentials: 'same-origin',
          headers: {Accept: 'application/json', 'X-CSRF-Token': csrf}, body: form});
        const payload = await readAnswer(r, true);
        if (!r.ok) throw new Error((payload && (payload.error || payload.message))
          || ('September returned HTTP ' + r.status + '.'));
        return payload;
      },
      async pushToGoogle(assetId) {
        const clientRoot = base.replace(/\/std\/[^/]+$/, '');
        const r = await fetch(clientRoot + '/creative/push/' + encodeURIComponent(assetId) + '/gads', {
          method: 'POST', credentials: 'same-origin',
          headers: {Accept: 'application/json', 'X-CSRF-Token': csrf}});
        const payload = await readAnswer(r, true);
        if (!r.ok) throw new Error((payload && (payload.error || payload.message))
          || ('September returned HTTP ' + r.status + '.'));
        return payload;
      },
      // The mount read is what holds the catalogs, so re-reading it is how
      // a newly uploaded asset becomes offerable. Inventing a row for it
      // instead would be claiming the account holds something September
      // has not actually seen.
      async remount() {
        const r = await fetch(base + '/mount', {credentials: 'same-origin',
          headers: {Accept: 'application/json'}});
        const payload = await readAnswer(r, false);
        if (!r.ok) throw new Error((payload && (payload.error || payload.message))
          || ('September returned HTTP ' + r.status + '.'));
        return payload;
      },
      async getAbs(url) {
        const r = await fetch(url, {credentials: 'same-origin', headers: {Accept: 'application/json'}});
        const payload = await readAnswer(r, false);
        if (!r.ok) throw new Error((payload && (payload.error || payload.message))
          || ('September returned HTTP ' + r.status + '.'));
        return payload;
      }
    };
  }

  function mount(root, payload) {
    const ctype = payload.type;
    const service = api(payload.base, payload.csrf);
    const AP = global.SeptemberAssetPicker;
    const GEO = global.SeptemberGeoPicker;
    // Round 64: the catalog is re-read after an upload, so the context is
    // no longer fixed for the life of the mount.
    let ctx = payload.context || {};
    let step = 0, busy = false, statusText = '', statusError = false;
    let validation = null, approval = null, saveTimer = null, saveState = '';
    let picker = null, pickerQuery = '';   // which asset slot's popup is open
    // Location panel transient state (the chosen ids live in the draft).
    let geoQuery = '', geoResults = [], geoLoading = false, geoError = '';
    let geoOptionsOpen = false, geoMode = 'location', geoModalOpen = false, geoSeq = 0, geoTimer = null;
    // Round 154b: after a named preset, "Enter another location" snapped back to it
    // (the preset is derived from the draft). Same fix as Performance Max (Sep 16):
    // this interface flag is the way in, and choosing it opens the picker.
    let geoCustom = false;

    // Each Demand Gen asset slot: the pool it draws from and Google's count
    // cap. The popup and the slot summary are the shared asset picker, so
    // this reads the exact same as Performance Max.
    const ASSET_SLOTS = {
      logoIds:        {label: 'Logos', kind: 'images', max: 5, hint: 'Square, at least 128×128.'},
      imageIds:       {label: 'Landscape images', kind: 'images', max: 20, hint: 'At least 600×314 at 1.91:1. Required if no square image is chosen.'},
      squareImageIds: {label: 'Square images', kind: 'images', max: 20, hint: 'At least 300×300 at 1:1. Required if no landscape image is chosen.'},
      videoIds:       {label: 'YouTube videos', kind: 'videos', max: 5, hint: 'Google Ads YouTube video assets on this account. If none are listed, the account has none; link and add videos in Google Ads first.'}
    };

    const blankDraft = () => ({
      name: '', budgetType: 'DAILY', dailyBudget: '', startDate: ctx.accountToday || '', endDate: '',
      goalMode: 'ACCOUNT_DEFAULT', conversionActionIds: [],
      bidding: BIDDING[ctype][0][0], targetCpa: '', targetRoasPercent: '',
      euPoliticalAdvertising: '',
      geoTargetType: 'PRESENCE_OR_INTEREST', locations: [], excludedLocations: [],
      proximities: [], allCountries: false, geoDisplay: {},
      languageId: '', groupName: '',
      // demand gen
      limitChannels: false,
      channels: Object.fromEntries(CHANNELS.map(([k]) => [k, true])),
      adKind: 'IMAGE', finalUrl: '', businessName: '', callToAction: '',
      logoIds: [], imageIds: [], squareImageIds: [], videoIds: [],
      headlinesText: '', longHeadlinesText: '', descriptionsText: '',
      // shopping
      merchantId: '', feedLabel: '', campaignPriority: '0', cpcBid: '',
      productMode: 'ALL', confirmedAll: false, itemIdsText: '',
      // display
      bundleName: '', bundleData: ''
    });
    let draft = blankDraft();
    if (payload.draft && typeof payload.draft === 'object' && payload.draft.ui) {
      draft = Object.assign(blankDraft(), payload.draft.ui);
    }

    function cat(name) {
      const value = ctx[name];
      if (value && typeof value === 'object') return value;
      return {state: 'unavailable', items: [], error: 'The account context did not include this catalog.'};
    }
    const complete = n => cat(n).state === 'complete' && Array.isArray(cat(n).items);
    const items = n => (complete(n) ? cat(n).items : []);
    const find = (n, id) => items(n).filter(x => String(x.id) === String(id))[0] || null;
    const images = () => items('assets').filter(a => a.type === 'IMAGE');
    const videos = () => items('assets').filter(a => a.type === 'YOUTUBE_VIDEO');

    function unavailable(name, label) {
      const c = cat(name);
      return `<div class="stdc-unavail"><strong>${esc(label)} could not be read from this account.</strong>
        <p>${esc(c.error || 'The account connection did not return this catalog.')}</p>
        <p class="stdc-muted">No picker is shown, because an empty list here would claim the account owns nothing and that is not what happened.</p></div>`;
    }

    /* ---- the plan the server compiles -------------------------------- */

    function buildPlan() {
      const plan = {
        schemaVersion: 1, type: ctype,
        clientSlug: ctx.clientSlug, customerId: ctx.customerId,
        currency: ctx.currency, contextRevision: ctx.contextRevision,
        status: 'PAUSED',
        name: draft.name.trim(),
        budgetType: draft.budgetType === 'TOTAL' ? 'TOTAL' : 'DAILY',
        dailyBudget: draft.dailyBudget.trim(),
        startDate: draft.startDate, endDate: draft.endDate || '',
        goalMode: draft.goalMode === 'SELECTED_ACTIONS' ? 'SELECTED_ACTIONS' : 'ACCOUNT_DEFAULT',
        conversionActionIds: draft.goalMode === 'SELECTED_ACTIONS' ? draft.conversionActionIds.slice() : [],
        bidding: draft.bidding,
        geoTargetType: draft.geoTargetType,
        allCountries: !!draft.allCountries,
        locations: draft.locations.slice(),
        excludedLocations: draft.excludedLocations.slice(),
        proximities: draft.proximities.map(p => p.place
          ? ({radius: p.radius, unit: p.unit, place: p.place, countryCode: p.countryCode})
          : ({radius: p.radius, unit: p.unit, lat: p.lat, lon: p.lon})),
        languageId: draft.languageId, groupName: draft.groupName.trim()
      };
      if (draft.euPoliticalAdvertising === 'yes') plan.euPoliticalAdvertising = true;
      if (draft.euPoliticalAdvertising === 'no') plan.euPoliticalAdvertising = false;
      if (draft.bidding === 'TARGET_CPA') plan.targetCpa = draft.targetCpa.trim();
      if (draft.bidding === 'TARGET_ROAS') plan.targetRoasPercent = draft.targetRoasPercent.trim();
      if (ctype === 'DEMAND_GEN') {
        plan.adKind = draft.adKind;
        plan.finalUrl = draft.finalUrl.trim();
        plan.businessName = draft.businessName.trim();
        plan.logoIds = draft.logoIds.slice();
        plan.headlines = linesOf(draft.headlinesText);
        plan.descriptions = linesOf(draft.descriptionsText);
        if (draft.limitChannels) plan.channels = Object.fromEntries(
          CHANNELS.map(([k]) => [k, !!draft.channels[k]]));
        if (draft.adKind === 'IMAGE') {
          plan.imageIds = draft.imageIds.slice();
          plan.squareImageIds = draft.squareImageIds.slice();
          if (draft.callToAction.trim()) plan.callToAction = draft.callToAction.trim();
        } else {
          plan.videoIds = draft.videoIds.slice();
          plan.longHeadlines = linesOf(draft.longHeadlinesText);
        }
      }
      if (ctype === 'SHOPPING') {
        plan.merchantId = draft.merchantId;
        plan.feedLabel = draft.feedLabel.trim();
        plan.campaignPriority = Number(draft.campaignPriority);
        plan.cpcBid = draft.cpcBid.trim();
        plan.products = draft.productMode === 'ALL'
          ? {mode: 'ALL', confirmedAll: !!draft.confirmedAll}
          : {mode: 'ITEM_IDS', itemIds: linesOf(draft.itemIdsText)};
      }
      if (ctype === 'DISPLAY') {
        plan.finalUrl = draft.finalUrl.trim();
        plan.mediaBundle = {name: draft.bundleName, data: draft.bundleData};
      }
      return plan;
    }

    function issues() {
      const out = [];
      if (!draft.name.trim()) out.push('Name the campaign.');
      if (!draft.dailyBudget.trim()) out.push(draft.budgetType === 'TOTAL' ? 'Set the total budget.' : 'Set the daily budget.');
      if (draft.budgetType === 'TOTAL' && (!draft.startDate || !draft.endDate)) out.push('A total campaign budget needs both a start date and an end date.');
      if (!draft.startDate) out.push('Choose a start date.');
      if (draft.goalMode === 'SELECTED_ACTIONS' && !draft.conversionActionIds.length) out.push('Choose at least one conversion action, or use the account’s primary goals.');
      if (draft.euPoliticalAdvertising !== 'yes' && draft.euPoliticalAdvertising !== 'no')
        out.push('Declare whether this campaign contains EU political advertising. There is no default, because the declaration is yours, not this page’s.');
      if (draft.bidding === 'TARGET_CPA' && !draft.targetCpa.trim()) out.push('Set the target CPA.');
      if (draft.bidding === 'TARGET_ROAS' && !draft.targetRoasPercent.trim()) out.push('Set the target ROAS.');
      if (!draft.allCountries && !draft.locations.length && !draft.proximities.length)
        out.push('Choose at least one location or radius, or select All countries and territories.');
      if (!draft.languageId) out.push('Choose the campaign language.');
      if (!draft.groupName.trim()) out.push('Name the ad group.');
      if (ctype === 'DEMAND_GEN') {
        if (!draft.finalUrl.trim()) out.push('Set the final URL.');
        if (!draft.businessName.trim()) out.push('Set the business name.');
        if (!draft.logoIds.length) out.push('Choose at least one logo (1 to 5).');
        if (!linesOf(draft.headlinesText).length) out.push('Write at least one headline (1 to 5, 40 characters).');
        if (!linesOf(draft.descriptionsText).length) out.push('Write at least one description (1 to 5, 90 characters).');
        if (draft.limitChannels && !CHANNELS.some(([k]) => draft.channels[k]))
          out.push('Switch on at least one channel, or stop limiting channels.');
        if (draft.adKind === 'IMAGE' && !draft.imageIds.length && !draft.squareImageIds.length)
          out.push('Choose a landscape image or a square image; the ad needs one of the two.');
        if (draft.adKind === 'VIDEO') {
          if (!draft.videoIds.length) out.push('Choose 1 to 5 YouTube video assets.');
          if (!linesOf(draft.longHeadlinesText).length) out.push('Write at least one long headline (1 to 5, 90 characters).');
        }
      }
      if (ctype === 'SHOPPING') {
        if (!draft.merchantId) out.push(complete('merchants') && !items('merchants').length
          ? 'This account has no Merchant Center link, so a Shopping campaign cannot be built here yet.'
          : 'Choose the Merchant Center account.');
        else { const m = find('merchants', draft.merchantId);
               if (m && m.status !== 'ENABLED') out.push('That Merchant Center link is not active.'); }
        if (!draft.feedLabel.trim()) out.push('Set the feed label.');
        if (!draft.cpcBid.trim()) out.push('Set the ad group CPC bid.');
        if (draft.productMode === 'ALL' && !draft.confirmedAll)
          out.push('Confirm this ad group should bid on every product in the feed.');
        if (draft.productMode === 'ITEM_IDS' && !linesOf(draft.itemIdsText).length)
          out.push('List the product item IDs, one per line.');
      }
      if (ctype === 'DISPLAY') {
        if (!draft.finalUrl.trim()) out.push('Set the final URL.');
        if (!draft.bundleData) out.push('Attach the HTML5 zip. The ad is the bundle.');
      }
      return out;
    }

    /* ---- drafts ------------------------------------------------------ */

    function queueSave() {
      saveState = 'saving…'; paintStatus();
      clearTimeout(saveTimer);
      saveTimer = setTimeout(async () => {
        try {
          await service.post('/draft', {plan: {ui: draft, type: ctype}});
          saveState = 'draft saved';
        } catch (e) { saveState = e.unread ? e.message : 'draft not saved: ' + e.message;   /* Round 923 */ }
        paintStatus();
      }, 700);
    }

    /* ---- rendering --------------------------------------------------- */

    const btn = (label, act, primary, extra) =>
      `<button type="button" class="stdc-btn${primary ? ' stdc-primary' : ''}" data-std="${act}" ${extra || ''}>${esc(label)}</button>`;
    const field = (label, inner, hint) =>
      `<label class="stdc-field"><span>${esc(label)}</span>${inner}${hint ? `<small>${esc(hint)}</small>` : ''}</label>`;
    const input = (name, value, attrs) =>
      `<input name="${name}" value="${esc(value)}" ${attrs || ''}>`;

    const slotList = cfg => (cfg.kind === 'videos' ? videos() : images());

    function assetSlot(name) {
      if (!complete('assets')) return unavailable('assets', 'The asset library');
      const cfg = ASSET_SLOTS[name];
      return AP.slot({name, label: cfg.label, hint: cfg.hint,
                      chosen: draft[name], list: slotList(cfg), max: cfg.max});
    }

    function pickerOverlay() {
      if (!picker) return '';
      const cfg = ASSET_SLOTS[picker];
      return AP.overlay({name: picker, title: 'Choose ' + cfg.label.toLowerCase(),
                         hint: cfg.hint, list: slotList(cfg), chosen: draft[picker],
                         query: pickerQuery, max: cfg.max,
                         // Images upload from here. A YouTube video does
                         // not: Google takes video assets by video id from a
                         // channel, never as a file, and a control that
                         // looked like it took one would be a lie.
                         upload: cfg.kind === 'videos' ? null : {
                           busy: upload.busy, message: upload.message,
                           bad: upload.bad,
                           note: cfg.hint + ' Up to 5,120 KB. It is added to this Google Ads account.'}});
    }

    /* Round 64. Jefe: "in the campaign builder i should be able to upload
       creative assets." The builder owns the request because it holds the
       account context; the picker is only told what to draw. */
    let upload = {busy: false, message: '', bad: false};

    const slotRole = name => (name === 'logoIds' ? 'LOGO'
      : name === 'squareImageIds' ? 'SQUARE_MARKETING_IMAGE' : 'MARKETING_IMAGE');

    async function uploadImages(files, slotName) {
      const list = Array.from(files || []).filter(Boolean);
      if (!list.length) return;
      upload = {busy: true, message: 'Uploading ' + list.length + ' file' + (list.length > 1 ? 's' : '') + '…', bad: false};
      repaintPicker();
      let done = 0;
      try {
        for (const file of list) {
          const saved = await service.upload(file, slotRole(slotName));
          await service.pushToGoogle(saved.id);
          done += 1;
        }
        const next = await service.remount();
        if (next && next.context) ctx = next.context;
        upload = {busy: false, bad: false,
                  message: done + ' uploaded and now in the account. If one is not listed below yet, Google is still cataloguing it; search or reopen the picker.'};
      } catch (err) {
        upload = {busy: false, bad: true,
                  /* Round 923: one full stop, and never "did not complete" over an unread answer. */
                  message: err.unread ? (done ? done + ' uploaded. ' : '') + err.message
                    : (done ? done + ' uploaded, then it stopped: ' : 'The upload did not complete: ')
                      + String(err.message || 'unknown error').replace(/\.?$/, '.')};
      }
      render();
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

    function budgetTypeCards() {
      const total = draft.budgetType === 'TOTAL';
      const card = (v, title, desc) => `<button type="button" class="stdc-btn${(v === 'TOTAL') === total ? ' stdc-primary' : ''}" data-std="budgettype" data-v="${v}">${esc(title)}<span class="stdc-muted"> ${esc(desc)}</span></button>`;
      return `<div class="stdc-choices">${card('DAILY', 'Average daily budget', 'No dates required.')}${card('TOTAL', 'Total campaign budget', 'Needs a start and an end date.')}</div>`;
    }
    function conversionSection() {
      const mode = draft.goalMode === 'SELECTED_ACTIONS' ? 'SELECTED_ACTIONS' : 'ACCOUNT_DEFAULT';
      const card = (v, title, desc) => `<button type="button" class="stdc-btn${mode === v ? ' stdc-primary' : ''}" data-std="goalmode" data-v="${v}">${esc(title)}<span class="stdc-muted"> ${esc(desc)}</span></button>`;
      const modes = `<div class="stdc-choices">${card('ACCOUNT_DEFAULT', 'Account default goals', 'Follows the account’s primary goals at serve time.')}${card('SELECTED_ACTIONS', 'Specific conversion actions', 'Pins the exact set this campaign optimizes toward.')}</div>`;
      if (mode !== 'SELECTED_ACTIONS') return modes;
      if (!complete('conversionActions')) return modes + unavailable('conversionActions', 'Conversion actions');
      const actions = items('conversionActions');
      if (!actions.length) return modes + '<p class="stdc-muted">This account returned no enabled conversion actions. Create one in the Search or Performance Max builder, or use account default goals.</p>';
      const chosen = draft.conversionActionIds || [];
      const rows = actions.map(a => `<label class="stdc-convrow"><input type="checkbox" data-std-conv data-id="${esc(String(a.id))}" ${chosen.indexOf(String(a.id)) >= 0 ? 'checked' : ''}> <span>${esc(a.name || a.label || String(a.id))}</span>${a.accountPrimary === true ? ' <span class="stdc-chip">account primary</span>' : ''}</label>`).join('');
      return modes + `<div class="stdc-convlist">${rows}</div>`;
    }
    function stepCampaign() {
      const bidding = BIDDING[ctype].map(([v, l]) =>
        `<option value="${v}" ${draft.bidding === v ? 'selected' : ''}>${esc(l)}</option>`).join('');
      const total = draft.budgetType === 'TOTAL';
      return `<h3>Campaign</h3>
        ${field('Campaign name', input('name', draft.name, 'maxlength="128"'))}
        <h4>Budget</h4>${budgetTypeCards()}
        ${field((total ? 'Total budget (' : 'Daily budget (') + esc(ctx.currency || '') + ')', input('dailyBudget', draft.dailyBudget, 'inputmode="decimal"'))}
        <div class="stdc-row">${field('Start date' + (total ? '' : ' (optional for daily)'), input('startDate', draft.startDate, 'type="date"'))}
        ${field('End date' + (total ? ' (required for total)' : ' (optional)'), input('endDate', draft.endDate, 'type="date"'))}</div>
        ${field('Bidding', `<select name="bidding">${bidding}</select>`)}
        ${draft.bidding === 'TARGET_CPA' ? field('Target CPA (' + esc(ctx.currency || '') + ')', input('targetCpa', draft.targetCpa, 'inputmode="decimal"')) : ''}
        ${draft.bidding === 'TARGET_ROAS' ? field('Target ROAS (%)', input('targetRoasPercent', draft.targetRoasPercent, 'inputmode="decimal"')) : ''}
        <h4>Conversion actions</h4>${conversionSection()}
        <fieldset class="stdc-eu"><legend>EU political advertising</legend>
          <p class="stdc-muted">A legal declaration under the EU transparency regulation. It has no default; the answer is the operator’s.</p>
          <label><input type="radio" name="euPoliticalAdvertising" value="no" ${draft.euPoliticalAdvertising === 'no' ? 'checked' : ''}> Does not contain EU political advertising</label>
          <label><input type="radio" name="euPoliticalAdvertising" value="yes" ${draft.euPoliticalAdvertising === 'yes' ? 'checked' : ''}> Contains EU political advertising</label>
        </fieldset>`;
    }

    // ---- the shared location panel -----------------------------------
    function geoItem(id) {
      return draft.geoDisplay[String(id)] || {id: String(id), name: String(id), canonicalName: String(id), reach: null, targetType: ''};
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
          const out = await service.getAbs('/c/' + encodeURIComponent(ctx.clientSlug) + '/geo/suggest?q=' + encodeURIComponent(q));
          if (seq !== geoSeq) return;
          geoLoading = false;
          if (out && out.state === 'complete') { geoResults = out.items || []; geoError = ''; }
          else { geoResults = []; geoError = (out && out.error) || 'The location search is unavailable right now.'; }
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
      else { draft.allCountries = false; geoCustom = true; geoModalOpen = true; geoMode = 'location'; }   // CUSTOM keeps whatever is chosen
      if (v !== 'CUSTOM') geoCustom = false;
      validation = null; approval = null; queueSave(); render();
    }
    function addRadius() {
      const get = k => { const el = root.querySelector('[data-geo-radius="' + k + '"]'); return el ? String(el.value).trim() : ''; };
      const radius = get('radius'), unit = get('unit') || 'MILES', place = get('place'), country = get('country') || 'US';
      if (!radius || isNaN(Number(radius)) || !place) {
        statusText = 'A radius needs a distance and a zip code or city.'; statusError = true; paintStatus(); return;
      }
      draft.proximities.push({radius: radius, unit: unit, place: place, countryCode: country});
      statusText = ''; statusError = false; validation = null; approval = null; queueSave(); render();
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
      const inc = e.target.closest('[data-geo-inc]'); if (inc) { const id = String(inc.dataset.id); const r = geoResults.find(x => String(x.id) === id); if (r) { geoRemember(r); if (draft.locations.indexOf(id) < 0) draft.locations.push(id); draft.excludedLocations = draft.excludedLocations.filter(x => x !== id); validation = null; approval = null; queueSave(); render(); } return true; }
      const exc = e.target.closest('[data-geo-exc]'); if (exc) { const id = String(exc.dataset.id); const r = geoResults.find(x => String(x.id) === id); if (r) { geoRemember(r); if (draft.excludedLocations.indexOf(id) < 0) draft.excludedLocations.push(id); draft.locations = draft.locations.filter(x => x !== id); validation = null; approval = null; queueSave(); render(); } return true; }
      const rem = e.target.closest('[data-geo-remove]'); if (rem) { draft.locations = draft.locations.filter(x => x !== String(rem.dataset.id)); validation = null; approval = null; queueSave(); render(); return true; }
      const unx = e.target.closest('[data-geo-unexclude]'); if (unx) { draft.excludedLocations = draft.excludedLocations.filter(x => x !== String(unx.dataset.id)); validation = null; approval = null; queueSave(); render(); return true; }
      const radd = e.target.closest('[data-geo-radius-add]'); if (radd) { addRadius(); return true; }
      const prem = e.target.closest('[data-geo-prox-remove]'); if (prem) { draft.proximities.splice(Number(prem.dataset.i), 1); validation = null; approval = null; queueSave(); render(); return true; }
      return false;
    }

    function stepWhere() {
      const langs = complete('languages')
        ? `<select name="languageId"><option value="">Choose…</option>${items('languages').map(l =>
            `<option value="${esc(l.id)}" ${String(draft.languageId) === String(l.id) ? 'selected' : ''}>${esc(l.name)}</option>`).join('')}</select>`
        : unavailable('languages', 'Languages');
      return `<h3>Locations and language</h3>
        ${GEO.panel(geoState())}
        ${field('Language', langs)}
        ${field('Ad group name', input('groupName', draft.groupName, 'maxlength="128"'))}`;
    }

    function stepType() {
      if (ctype === 'DEMAND_GEN') {
        const channels = draft.limitChannels ? `<div class="stdc-channels">${CHANNELS.map(([k, l]) =>
          `<label><input type="checkbox" data-chan="${k}" ${draft.channels[k] ? 'checked' : ''}> ${esc(l)}</label>`).join('')}</div>` : '';
        const shared = `
          ${field('Final URL', input('finalUrl', draft.finalUrl, 'type="url" placeholder="https://"'))}
          ${field('Business name', input('businessName', draft.businessName, 'maxlength="25"'), 'Up to 25 characters.')}
          ${assetSlot('logoIds')}
          ${field('Headlines, one per line (1 to 5)', `<textarea name="headlinesText" rows="3" maxlength="600">${esc(draft.headlinesText)}</textarea>`, '40 characters each.')}
          ${field('Descriptions, one per line (1 to 5)', `<textarea name="descriptionsText" rows="3" maxlength="900">${esc(draft.descriptionsText)}</textarea>`, '90 characters each.')}`;
        const image = `
          ${assetSlot('imageIds')}
          ${assetSlot('squareImageIds')}
          ${field('Call to action (optional)', input('callToAction', draft.callToAction, 'maxlength="15"'))}`;
        const video = `
          ${assetSlot('videoIds')}
          ${field('Long headlines, one per line (1 to 5)', `<textarea name="longHeadlinesText" rows="2" maxlength="900">${esc(draft.longHeadlinesText)}</textarea>`, '90 characters each.')}`;
        return `<h3>Demand Gen ad</h3>
          <label class="stdc-check"><input type="checkbox" name="limitChannels" ${draft.limitChannels ? 'checked' : ''}> Limit channels (otherwise the campaign runs on all six)</label>
          ${channels}
          <div class="stdc-geo-type">
            <button type="button" class="stdc-btn${draft.adKind === 'IMAGE' ? ' stdc-primary' : ''}" data-std="ad-kind" data-v="IMAGE">Image ad</button>
            <button type="button" class="stdc-btn${draft.adKind === 'VIDEO' ? ' stdc-primary' : ''}" data-std="ad-kind" data-v="VIDEO">Video ad</button>
            <small class="stdc-muted">Video campaigns cannot be created through the Google Ads API; a Demand Gen video ad is the API’s way to buy YouTube video placements.</small>
          </div>
          ${shared}${draft.adKind === 'IMAGE' ? image : video}`;
      }
      if (ctype === 'SHOPPING') {
        // 2026-09-14, from the audit: a complete read that returns nothing
        // is not the same as a failed read, and it is not the same as a
        // choice either. This account has no Merchant Center link, so the
        // builder used to render a dropdown holding only "Choose…" while
        // the validator said "Choose the Merchant Center account", which a
        // person cannot do. An empty catalog gets its own sentence, and it
        // says where the missing thing comes from.
        const merchants = !complete('merchants')
          ? unavailable('merchants', 'Merchant Center links')
          : !items('merchants').length
          ? `<div class="stdc-empty" role="note"><strong>This account has no Merchant Center link.</strong>
             <p>A Shopping campaign advertises a product feed, so it cannot be built until one is linked. Link the Merchant Center account in Google Ads, then reopen this builder.</p></div>`
          : `<select name="merchantId"><option value="">Choose…</option>${items('merchants').map(m =>
              `<option value="${esc(m.id)}" ${String(draft.merchantId) === String(m.id) ? 'selected' : ''}>${esc(m.name || m.id)}${(m.status && m.status !== 'UNKNOWN' && m.status !== 'ENABLED') ? ' · ' + esc(m.status) : ''}</option>`).join('')}</select>`;
        return `<h3>Shopping</h3>
          ${field('Merchant Center account', merchants, 'Only an active link can serve products.')}
          <div class="stdc-row">
          ${field('Feed label', input('feedLabel', draft.feedLabel, 'maxlength="20"'))}
          ${field('Campaign priority', `<select name="campaignPriority">${[0, 1, 2].map(p =>
            `<option value="${p}" ${Number(draft.campaignPriority) === p ? 'selected' : ''}>${p}</option>`).join('')}</select>`,
            'When the same product is in several Shopping campaigns, the numerically higher priority bids.')}</div>
          ${field('Ad group CPC bid (' + esc(ctx.currency || '') + ')', input('cpcBid', draft.cpcBid, 'inputmode="decimal"'))}
          <div class="stdc-geo-type">
            <button type="button" class="stdc-btn${draft.productMode === 'ALL' ? ' stdc-primary' : ''}" data-std="prod-mode" data-v="ALL">All products</button>
            <button type="button" class="stdc-btn${draft.productMode === 'ITEM_IDS' ? ' stdc-primary' : ''}" data-std="prod-mode" data-v="ITEM_IDS">Specific item IDs</button>
          </div>
          ${draft.productMode === 'ALL'
            ? `<label class="stdc-check"><input type="checkbox" name="confirmedAll" ${draft.confirmedAll ? 'checked' : ''}> Bid on every product in the feed with this one CPC</label>`
            : field('Product item IDs, one per line', `<textarea name="itemIdsText" rows="5">${esc(draft.itemIdsText)}</textarea>`,
                'Everything not listed is excluded by the tree’s Other node, so only these items are bid on.')}`;
      }
      return `<h3>Display upload ad</h3>
        <p class="stdc-gate">${esc(HTML5_GATE)}</p>
        ${field('Final URL', input('finalUrl', draft.finalUrl, 'type="url" placeholder="https://"'))}
        <div class="stdc-field"><span>HTML5 zip bundle</span>
          <input type="file" accept=".zip,application/zip" data-std-file>
          <small>${draft.bundleName ? esc(draft.bundleName) + ' · attached' : 'Up to ' + (BUNDLE_MAX / 1000) + ' KB. The ad is the bundle; there is nothing to create without it.'}</small></div>`;
    }

    function stepReview() {
      const local = issues();
      const v = validation;
      const googleLine = v ? (v.google ? `<p class="stdc-verdict ${v.google.status === 'VALIDATED' ? 'good' : v.google.status === 'ERROR' ? 'bad' : ''}"><strong>Google:</strong> ${esc(v.google.message || v.google.status)}</p>${(v.google.fixes || []).map(f => `<p class="stdc-fix">${esc(f)}</p>`).join('')}` : '') : '';
      const ours = v ? (v.errors && v.errors.length
        ? `<p class="stdc-verdict bad"><strong>September compiler:</strong> ${esc(v.errors[0])}</p>`
        : `<p class="stdc-verdict good"><strong>September compiler:</strong> compiled, ${v.operationCount} operations.</p>`) : '';
      return `<h3>Review and validate</h3>
        ${local.length ? `<ul class="stdc-issues">${local.map(i => `<li>${esc(i)}</li>`).join('')}</ul>`
                       : '<p class="stdc-muted">Nothing missing on this page. Validation is the server’s and Google’s call, not this list’s.</p>'}
        ${btn('Validate with Google', 'validate', true, local.length ? 'disabled' : '')}
        ${ours}${googleLine}
        ${v && v.google && v.google.status === 'VALIDATED' && !v.errors.length
          ? `<div class="stdc-publish">
              <p class="stdc-muted">Google validated this exact campaign and created nothing. Approving binds this exact campaign for thirty minutes; publishing creates it PAUSED.</p>
              ${approval
                ? `<p class="stdc-verdict good">${esc(approval.summary && approval.summary.message || 'Approved.')}</p>
                   <label class="stdc-check"><input type="checkbox" data-std-approve> I approve creating this exact campaign as paused.</label>
                   ${btn('Publish paused campaign', 'publish', true, 'disabled')}`
                : btn('Approve this campaign', 'approve', true)}
             </div>`
          : ''}`;
    }

    const STEPS = [
      ['Campaign', stepCampaign],
      ['Locations and language', stepWhere],
      [TYPE_LABEL[ctype] || 'Details', stepType],
      ['Review', stepReview]
    ];

    function paintStatus() {
      const el = root.querySelector('[data-std-status]');
      if (el) { el.textContent = [statusText, saveState].filter(Boolean).join(' · '); el.classList.toggle('bad', statusError); }
    }

    function render() {
      const nav = STEPS.map(([label], i) =>
        `<button type="button" class="stdc-step${i === step ? ' stdc-on' : ''}" data-std="step" data-i="${i}">${i + 1}. ${esc(label)}</button>`).join('');
      root.innerHTML = `<div class="stdc">
        <nav class="stdc-nav">${nav}</nav>
        <section class="stdc-body">${STEPS[step][1]()}</section>
        <footer class="stdc-foot">
          ${step > 0 ? btn('Back', 'back') : ''}
          ${step < STEPS.length - 1 ? btn('Next', 'next', true) : ''}
          <span class="stdc-status" role="status" aria-live="polite" data-std-status></span>
        </footer></div>${pickerOverlay()}`;
      paintStatus();
    }

    /* ---- events, delegated inside the host only ----------------------- */

    root.addEventListener('input', e => {
      const el = e.target;
      if (el.hasAttribute('data-ap-q')) {
        pickerQuery = el.value;
        repaintPicker();
        const q = root.querySelector('[data-ap-q]');
        if (q) { const v = q.value; q.focus(); try { q.setSelectionRange(v.length, v.length); } catch (_) {} }
        return;
      }
      if (el.hasAttribute('data-geo-q')) { geoQuery = el.value; runGeoSearch(); return; }
      if (el.name && Object.hasOwn(draft, el.name)) {
        draft[el.name] = el.type === 'checkbox' ? el.checked : el.value;
        validation = null; approval = null; queueSave();
        if (el.name === 'bidding' || el.name === 'limitChannels') render();
      }
    });
    root.addEventListener('change', e => {
      const el = e.target;
      if (el.hasAttribute('data-ap-upload')) {
        const files = el.files; el.value = '';
        uploadImages(files, picker); return;
      }
      if (el.dataset.chan) { draft.channels[el.dataset.chan] = el.checked; validation = null; approval = null; queueSave(); return; }
      if (el.hasAttribute('data-std-conv')) {
        const id = String(el.dataset.id), cur = draft.conversionActionIds || [];
        draft.conversionActionIds = el.checked ? [...new Set([...cur, id])] : cur.filter(x => x !== id);
        validation = null; approval = null; queueSave(); return;
      }
      if (el.hasAttribute('data-std-approve')) {
        const pub = root.querySelector('[data-std=publish]');
        if (pub) pub.disabled = !el.checked;
        return;
      }
      if (el.hasAttribute('data-geo-preset')) { applyGeoPreset(el.value); return; }
      if (el.hasAttribute('data-geo-presence')) { draft.geoTargetType = el.value; validation = null; approval = null; queueSave(); return; }
      if (el.hasAttribute('data-std-file')) {
        const file = el.files && el.files[0];
        if (!file) return;
        if (file.size > BUNDLE_MAX) { statusText = 'That zip is over ' + (BUNDLE_MAX / 1000) + ' KB.'; statusError = true; el.value = ''; paintStatus(); return; }
        const reader = new FileReader();
        reader.onload = () => {
          draft.bundleName = file.name;
          draft.bundleData = String(reader.result).split(',')[1] || '';
          statusText = ''; statusError = false; validation = null; approval = null; queueSave(); render();
        };
        reader.readAsDataURL(file);
      }
    });
    root.addEventListener('click', async e => {
      // The shared asset picker: open a slot's popup, drop a chosen asset,
      // toggle one inside the popup, or close it. Same attributes the
      // Performance Max builder wires, because it is the same picker.
      const add = e.target.closest('[data-ap-add]');
      if (add) { if (add.disabled) return; picker = add.dataset.slot; pickerQuery = ''; render(); return; }
      const rm = e.target.closest('[data-ap-remove]');
      if (rm) { const s = rm.dataset.slot; draft[s] = draft[s].filter(x => x !== rm.dataset.id); validation = null; approval = null; queueSave(); render(); return; }
      const tog = e.target.closest('[data-ap-toggle]');
      if (tog) {
        if (tog.disabled || !picker) return;
        const cfg = ASSET_SLOTS[picker], list = draft[picker], id = String(tog.dataset.id);
        const at = list.indexOf(id);
        if (at >= 0) list.splice(at, 1);
        else { if (cfg.max && list.length >= cfg.max) return; list.push(id); }
        validation = null; approval = null; queueSave(); repaintPicker(); return;
      }
      const done = e.target.closest('[data-ap-done]');
      if (done) { closePicker(); return; }

      // The shared location picker: presets, options toggle, include/exclude
      // from the live search, remove a chip, and radius. Same attributes the
      // Performance Max builder wires.
      if (handleGeoClick(e)) return;

      const b = e.target.closest('[data-std]');
      if (!b || busy) return;
      const act = b.dataset.std;
      if (act === 'step') { step = Number(b.dataset.i); render(); return; }
      if (act === 'back') { step = Math.max(0, step - 1); render(); return; }
      if (act === 'next') { step = Math.min(STEPS.length - 1, step + 1); render(); return; }
      if (act === 'ad-kind') { draft.adKind = b.dataset.v; validation = null; approval = null; queueSave(); render(); return; }
      if (act === 'prod-mode') { draft.productMode = b.dataset.v; validation = null; approval = null; queueSave(); render(); return; }
      if (act === 'budgettype') { draft.budgetType = b.dataset.v; validation = null; approval = null; queueSave(); render(); return; }
      if (act === 'goalmode') { draft.goalMode = b.dataset.v; validation = null; approval = null; queueSave(); render(); return; }
      if (act === 'validate') {
        busy = true; statusText = 'Asking September, then Google…'; statusError = false; paintStatus();
        try { validation = await service.post('/validate', {plan: buildPlan()}); approval = null; statusText = ''; }
        catch (err) { statusText = err.unread ? err.message : 'Validation could not run: ' + err.message; statusError = true; }
        busy = false; render();
      }
      if (act === 'approve') {
        busy = true; statusText = 'Binding this exact campaign…'; statusError = false; paintStatus();
        try { approval = await service.post('/approve', {plan: buildPlan()}); statusText = ''; }
        catch (err) { statusText = err.unread ? err.message : 'Approval did not complete: ' + err.message; statusError = true; }
        busy = false; render();
      }
      if (act === 'publish') {
        if (!approval || !root.querySelector('[data-std-approve]')?.checked) {
          statusText = 'Approve this exact campaign first.'; statusError = true; paintStatus(); return;
        }
        busy = true; statusText = 'Submitting the approved campaign…'; statusError = false; paintStatus();
        try {
          const out = await service.post('/publish', {token: approval.token});
          approval = null; validation = null;
          statusText = out.changeLogLine || ('Created. ' + ((out.resourceNames || []).length) + ' resources.');
          statusError = false;
        } catch (err) { statusText = err.unread ? err.message : 'Publish did not complete: ' + err.message; statusError = true; }
        busy = false; render();
      }
    });

    render();
  }

  global.SeptemberStandardCampaigns = {mount};
})(typeof window !== 'undefined' ? window : this);
