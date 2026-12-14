/* September, the shared location picker (round 43).

   Jefe: the location entry should be one popup for state, city, zip and
   radius, with include and exclude together, and the radius should be a zip
   code, not latitude and longitude. So "Enter another location" now opens a
   single modal, the way Google's advanced location search does:

     - one search that returns states, cities and zips (Google's own
       SuggestGeoTargetConstants), each row Include or Exclude;
     - the targeted and excluded lists in the same place, with reach;
     - a Radius tab that takes a zip code or city, which Google geocodes
       server-side (ProximityInfo.address), so no latitude and longitude.

   Two things Google's own screen has that this cannot, because the Google
   Ads API exposes neither and this product will not fake them: the
   highlighted-area map (no boundary geometry) and per-place reach for a
   radius. Reach on a location suggestion is Google's own and shown as read.

   Pure and stateless like the asset picker: it returns HTML and reads
   through data-geo-* attributes; the chosen ids and the modal's open state
   live in whichever builder mounts it. */
(function (global) {
  'use strict';

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  const US = {id: '2840', name: 'United States'};
  const CA = {id: '2124', name: 'Canada'};
  const PRESETS = [
    ['ALL', 'All countries and territories'],
    ['US_CA', 'United States and Canada'],
    ['US', 'United States'],
    ['CUSTOM', 'Enter another location']
  ];
  const COUNTRIES = [['US', 'United States'], ['CA', 'Canada'], ['GB', 'United Kingdom'],
                     ['AU', 'Australia'], ['NZ', 'New Zealand'], ['IE', 'Ireland']];

  function reachText(reach) {
    if (reach === null || reach === undefined) return 'reach not reported by Google';
    try { return Number(reach).toLocaleString() + ' reach'; }
    catch (e) { return reach + ' reach'; }
  }

  /* The place name Google shows, with the city put back in.

     Google's canonical name for a postal code is "zip, state, country" with
     no city in it. The suggest response also returns the place's parent
     hierarchy, and the city (or, where Google files a zip under a county,
     the county) lives there. So the label is the place's own name followed
     by the parents Google returns that the canonical name left out, which
     reads zip, city, state, country. Nothing is invented: when Google gives
     no city level parent, the canonical name is shown unchanged. */
  function placeLabel(item) {
    const base = String((item && (item.canonicalName || item.name || item.id)) || '');
    const parents = (item && Array.isArray(item.parents)) ? item.parents.filter(Boolean) : [];
    if (!parents.length || !base) return base;
    const extra = parents.filter(p => base.indexOf(p) === -1);
    if (extra.length !== 1) return base;              // none, or ambiguous: show as read
    const parts = base.split(',').map(s => s.trim());
    parts.splice(1, 0, String(extra[0]).trim());      // right after the place's own name
    return parts.join(', ');
  }

  function chip(item, removeAttr) {
    return `<div class="geo-chip">
      <div class="geo-chip-main"><span class="geo-chip-name">${esc(placeLabel(item))}</span>
      <span class="geo-chip-meta">${item.targetType ? esc(String(item.targetType).replace(/_/g, ' ').toLowerCase()) + ' · ' : ''}${esc(reachText(item.reach))}</span></div>
      <button type="button" class="geo-chip-x" ${removeAttr} data-id="${esc(item.id)}" aria-label="Remove ${esc(item.name || item.id)}">×</button>
    </div>`;
  }

  function proxChip(p, i) {
    const where = p.place ? p.place + (p.countryCode ? ', ' + p.countryCode : '') : (p.lat + ', ' + p.lon);
    return `<div class="geo-chip">
      <div class="geo-chip-main"><span class="geo-chip-name">${esc(p.radius)} ${esc((p.unit || 'MILES').toLowerCase())} around ${esc(where)}</span>
      <span class="geo-chip-meta">radius · Google geocodes the center</span></div>
      <button type="button" class="geo-chip-x" data-geo-prox-remove data-i="${i}" aria-label="Remove radius">×</button>
    </div>`;
  }

  /* The live match list inside the modal. Repainted on its own as the
     operator types, so the caret stays put. */
  function resultsHtml(state) {
    if (state.loading) return `<div class="geo-results"><p class="geo-muted">Searching…</p></div>`;
    if (state.error) return `<div class="geo-results"><p class="geo-muted geo-bad">${esc(state.error)}</p></div>`;
    if (!state.query || state.query.trim().length < 2) return `<div class="geo-results"><p class="geo-muted">Type a state, city or zip code to search.</p></div>`;
    const rows = (state.results || []);
    if (!rows.length) return `<div class="geo-results"><p class="geo-muted">No place matches “${esc(state.query)}”.</p></div>`;
    const inc = new Set((state.chosen || []).map(x => String(x.id)));
    const exc = new Set((state.excluded || []).map(x => String(x.id)));
    return `<div class="geo-results"><table class="geo-matches"><thead><tr><th>Location</th><th>Reach</th><th></th></tr></thead><tbody>${
      rows.map(r => {
        const on = inc.has(String(r.id)), off = exc.has(String(r.id));
        return `<tr>
          <td><span class="geo-m-name">${esc(placeLabel(r))}</span> <span class="geo-m-type">${esc(String(r.targetType || '').replace(/_/g, ' ').toLowerCase())}</span></td>
          <td class="geo-m-reach">${r.reach === null || r.reach === undefined ? '<span class="geo-muted">not reported</span>' : esc(Number(r.reach).toLocaleString())}</td>
          <td class="geo-m-actions">
            ${on ? '<span class="geo-muted">included</span>' : `<button type="button" class="geo-link" data-geo-inc data-id="${esc(r.id)}">Include</button>`}
            ${off ? '<span class="geo-muted">excluded</span>' : `<button type="button" class="geo-link" data-geo-exc data-id="${esc(r.id)}">Exclude</button>`}
          </td></tr>`;
      }).join('')
    }</tbody></table></div>`;
  }

  /* The modal: one popup, Location and Radius tabs, the same for every
     builder because it is the same code. */
  function modal(state) {
    const loc = state.mode !== 'radius';
    const body = loc ? `
      <div class="geo-searchbox">
        <input type="search" data-geo-q value="${esc(state.query || '')}" placeholder="Search a state, city or zip code" autocomplete="off" aria-label="Search locations">
      </div>
      <div data-geo-results>${resultsHtml(state)}</div>
      <div class="geo-lists">
        <div><div class="geo-list-h">Targeted (${(state.chosen || []).length})</div>
          <div class="geo-chips">${(state.chosen || []).map(x => chip(x, 'data-geo-remove')).join('') || '<span class="geo-muted geo-none">None yet.</span>'}</div></div>
        <div><div class="geo-list-h">Excluded (${(state.excluded || []).length})</div>
          <div class="geo-chips">${(state.excluded || []).map(x => chip(x, 'data-geo-unexclude')).join('') || '<span class="geo-muted geo-none">None.</span>'}</div></div>
      </div>` : `
      <div class="geo-radrow">
        <label>Radius<input type="text" inputmode="decimal" data-geo-radius="radius" value="10"></label>
        <label>Unit<select data-geo-radius="unit"><option value="MILES">miles</option><option value="KILOMETERS">km</option></select></label>
        <label class="geo-radplace">Zip code or city<input type="text" data-geo-radius="place" placeholder="e.g. 92563 or Los Angeles"></label>
        <label>Country<select data-geo-radius="country">${COUNTRIES.map(([c, n]) => `<option value="${c}"${c === 'US' ? ' selected' : ''}>${esc(n)}</option>`).join('')}</select></label>
        <button type="button" class="geo-btn" data-geo-radius-add>Add radius</button>
      </div>
      <p class="geo-muted">Up to 500 miles or 800 km. Google geocodes the zip or city to a point; no latitude or longitude to enter.</p>
      <div class="geo-chips">${(state.proximities || []).map((p, i) => proxChip(p, i)).join('') || '<span class="geo-muted geo-none">No radius targets.</span>'}</div>`;
    // Round 154: the modal is a shared panel (panels.js), closed by its
    // Close, Escape from anywhere and a tap on the shade around it; the
    // builder hears "sept:panel-close" and gives focus back to its opener.
    return `<div class="geo-overlay">
      <div class="geo-modal" role="dialog" aria-modal="true" aria-label="Add locations" data-panel>
        <header class="geo-modal-head">
          <strong>Add locations</strong>
          <button type="button" class="geo-close" data-geo-done data-panel-close aria-label="Close">×</button>
        </header>
        <div class="geo-tabs">
          <button type="button" class="geo-tab${loc ? ' is-on' : ''}" data-geo-tab value="location">Location</button>
          <button type="button" class="geo-tab${loc ? '' : ' is-on'}" data-geo-tab value="radius">Radius</button>
        </div>
        <div class="geo-modal-body">${body}</div>
        <footer class="geo-modal-foot"><button type="button" class="geo-done" data-geo-done>Done</button></footer>
      </div>
    </div>`;
  }

  /* The inline panel: presets, the presence choice, and (for a custom set)
     a summary of what is chosen with the button that opens the modal. */
  function panel(state) {
    const presetRadios = PRESETS.map(([v, l]) =>
      `<label class="geo-radio"><input type="radio" name="geo-preset" data-geo-preset value="${v}" ${state.preset === v ? 'checked' : ''}> ${esc(l)}</label>`
    ).join('');

    const custom = state.preset === 'CUSTOM' ? `
      <div class="geo-custom">
        <div class="geo-summary">
          <div><div class="geo-list-h">Targeted (${(state.chosen || []).length})</div>
            <div class="geo-chips">${(state.chosen || []).map(x => chip(x, 'data-geo-remove')).join('') || '<span class="geo-muted geo-none">None yet. A campaign with none reaches all regions.</span>'}</div></div>
          <div><div class="geo-list-h">Excluded (${(state.excluded || []).length})</div>
            <div class="geo-chips">${(state.excluded || []).map(x => chip(x, 'data-geo-unexclude')).join('') || '<span class="geo-muted geo-none">None.</span>'}</div></div>
        </div>
        ${(state.proximities || []).length ? `<div class="geo-list-h">Radius targets</div><div class="geo-chips">${state.proximities.map((p, i) => proxChip(p, i)).join('')}</div>` : ''}
        <button type="button" class="geo-open" data-geo-open data-panel-opener aria-haspopup="dialog">+ Add locations or radius</button>
      </div>` : '';

    // 2026-09-14 (Jefe): radius targets used to render only under the Custom
    // preset. A draft carrying a proximity, then switched to a named preset,
    // kept that proximity in the plan with nothing on screen about it. A
    // Performance Max draft in exactly that state failed validation with
    // "Proximity 1 needs a radius of 1 to 500", the Fix link led to a step
    // showing no proximity at all, and the interface offered no way to remove
    // it. Radius targets now show wherever they exist, with their remove
    // control. Hiding a targeting decision that is still in the plan is the
    // defect; nothing is discarded on the person's behalf to paper over it.
    const radii = (state.proximities || []).length ? `
      <div class="geo-radii">
        <div class="geo-list-h">Radius targets (${(state.proximities || []).length})</div>
        <div class="geo-chips">${state.proximities.map((p, i) => proxChip(p, i)).join('')}</div>
      </div>` : '';

    const presence = state.optionsOpen ? `
      <div class="geo-options">
        <div class="geo-options-h">Include</div>
        <label class="geo-radio"><input type="radio" name="geo-presence" data-geo-presence value="PRESENCE_OR_INTEREST" ${state.presence !== 'PRESENCE' ? 'checked' : ''}> Presence or interest: people in, regularly in, or who have shown interest in your included locations (recommended)</label>
        <label class="geo-radio"><input type="radio" name="geo-presence" data-geo-presence value="PRESENCE" ${state.presence === 'PRESENCE' ? 'checked' : ''}> Presence: people in or regularly in your included locations</label>
        <p class="geo-muted">Exclusions are always by presence; that is Google's rule, not a setting.</p>
      </div>` : '';

    return `<div class="geo-panel">
      <div class="geo-h">Select locations for this campaign</div>
      <div class="geo-presets">${presetRadios}</div>
      ${custom}
      ${state.preset === 'CUSTOM' ? '' : radii}
      <button type="button" class="geo-optlink" data-geo-options-toggle aria-expanded="${state.optionsOpen ? 'true' : 'false'}">${state.optionsOpen ? '▾' : '▸'} Location options</button>
      ${presence}
      ${state.modalOpen ? modal(state) : ''}
    </div>`;
  }

  global.SeptemberGeoPicker = {panel, modal, resultsHtml, US, CA};
})(typeof window !== 'undefined' ? window : this);
