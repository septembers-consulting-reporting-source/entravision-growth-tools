/* September, the shared asset picker (round 40).

   Jefe: "it should be a button for add that particular asset then a pop up
   with the available assets. pmax should look the exact same."

   Before this, both builders showed every asset as a long inline checkbox
   list, repeated per slot. This is the pattern Google Ads itself uses: a
   labelled slot shows what is chosen, an Add button opens a popup of the
   account's assets, and the popup is the same in Demand Gen and Performance
   Max because it is literally the same code.

   Pure and stateless. It returns HTML strings and reads through data
   attributes; the state (which slot is open, the search text, the chosen
   ids) lives in whichever builder mounts it, so the picker never has to
   know which builder it is inside. The two builders wire the same five
   attributes:

     data-ap-add    data-slot="<name>"            open the popup for a slot
     data-ap-remove data-slot="<name>" data-id     drop one chosen asset
     data-ap-toggle data-id                        toggle one in the popup
     data-ap-q                                      the popup search box
     data-ap-done                                  close the popup

   Thumbnails: an image asset carries a Google hosted full size URL, so it
   is shown. A YouTube video asset is NOT shown as a picture: pulling a
   YouTube thumbnail would make the page depend on a third party host to
   say what the asset is, which is the same call the Performance Max
   builder already made. A video reads as its name and id instead. */
(function (global) {
  'use strict';

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  function thumb(asset) {
    if (!asset) return '<span class="ap-thumb ap-thumb-ph" aria-hidden="true">?</span>';
    if (asset.type === 'YOUTUBE_VIDEO') {
      return `<span class="ap-thumb ap-thumb-video" aria-hidden="true"><span class="ap-play">▶</span></span>`;
    }
    if (asset.url) {
      return `<img class="ap-thumb" loading="lazy" src="${esc(asset.url)}" alt="">`;
    }
    return '<span class="ap-thumb ap-thumb-ph" aria-hidden="true">▧</span>';
  }

  function dims(asset) {
    if (!asset) return '';
    if (asset.type === 'YOUTUBE_VIDEO') return 'YouTube video';
    return asset.width ? asset.width + '×' + asset.height : 'size not reported';
  }

  /* One slot: the label with its count, the chosen assets as removable
     thumbnails, and the Add button that opens the popup. */
  function slot(opts) {
    const {name, label, hint, chosen, list, max} = opts;
    const find = id => (list || []).filter(a => String(a.id) === String(id))[0] || null;
    const count = chosen.length;
    const range = max ? ` (${count}/${max})` : (count ? ` (${count})` : '');
    const chips = chosen.map(id => {
      const a = find(id);
      return `<span class="ap-chip">${thumb(a)}
        <span class="ap-chip-body"><span class="ap-chip-name">${esc(a ? (a.name || a.id) : id)}</span>
        <span class="ap-chip-dim">${esc(a ? dims(a) : 'no longer in the account')}</span></span>
        <button type="button" class="ap-chip-x" data-ap-remove data-slot="${esc(name)}" data-id="${esc(id)}" aria-label="Remove ${esc(a ? (a.name || a.id) : id)}">×</button>
      </span>`;
    }).join('');
    const full = max && count >= max;
    return `<div class="ap-slot" data-ap-slot="${esc(name)}">
      <div class="ap-slot-head"><span class="ap-slot-label">${esc(label)}${range}</span>${hint ? `<small class="ap-muted">${esc(hint)}</small>` : ''}</div>
      <div class="ap-chips">${chips || '<span class="ap-muted ap-none">None chosen yet.</span>'}</div>
      <button type="button" class="ap-add" data-ap-add data-slot="${esc(name)}" data-panel-opener aria-haspopup="dialog"${full ? ' disabled' : ''}>+ Add ${esc(label.toLowerCase())}</button>
    </div>`;
  }

  /* Round 64. Jefe: "in the campaign builder i should be able to upload
     creative assets." Until now the only way into the account's image
     library was the separate Creative page, which meant leaving a half
     built campaign to go and fetch a picture.

     No new write door is opened for this. The file goes through the same
     two guarded, audited endpoints the Creative library already uses: the
     media upload, which decodes the bytes and checks the real format
     rather than trusting what the browser called it, and the push, which
     creates the account asset through the same writer publishing uses.
     The picker only supplies the control; the builder that mounts it owns
     the request, because the builder is what holds the account context.

     State is passed in rather than held: {busy, message, bad} so the row
     can say what is happening without the picker keeping any of it. */
  function uploadRow(upload) {
    if (!upload) return '';
    const {busy, message, bad, accept, note} = upload;
    const status = message
      ? `<p class="ap-upload-msg${bad ? ' is-bad' : ''}" role="status">${esc(message)}</p>`
      : '';
    return `<div class="ap-upload">
      <label class="ap-upload-btn${busy ? ' is-busy' : ''}">
        <input type="file" data-ap-upload accept="${esc(accept || 'image/png,image/jpeg,image/gif')}" multiple${busy ? ' disabled' : ''}>
        <span>${busy ? 'Uploading…' : 'Upload from this computer'}</span>
      </label>
      <small class="ap-muted">${esc(note || 'PNG, JPG or GIF up to 5,120 KB. It is added to this Google Ads account and stays there.')}</small>
      ${status}
    </div>`;
  }

  /* The popup: search, a grid of the account's assets, each a toggle, with
     a live count and a Done button. `problem(asset)` is optional; when it
     returns a reason, an asset that is not already chosen is shown disabled
     with the reason, the same honesty the inline grid had. */
  function overlay(opts) {
    const {name, title, hint, list, chosen, query, max, problem, upload} = opts;
    const q = String(query || '').trim().toLowerCase();
    const shown = (list || []).filter(a => !q
      || String(a.name || '').toLowerCase().indexOf(q) >= 0
      || String(a.id).indexOf(q) >= 0);
    const full = max && chosen.length >= max;
    const cards = shown.slice(0, 200).map(a => {
      const on = chosen.includes(String(a.id));
      const reason = problem ? problem(a) : '';
      const blocked = !on && (reason || full);
      return `<button type="button" class="ap-card${on ? ' is-on' : ''}${blocked ? ' is-blocked' : ''}" data-ap-toggle data-id="${esc(a.id)}"${blocked ? ' disabled' : ''} aria-pressed="${on}">
        <span class="ap-card-thumb">${thumb(a)}${on ? '<span class="ap-card-check" aria-hidden="true">✓</span>' : ''}</span>
        <span class="ap-card-name">${esc(a.name || a.id)}</span>
        <span class="ap-card-dim">${esc(dims(a))}</span>
        ${reason && !on ? `<span class="ap-card-why">${esc(reason)}</span>` : ''}
      </button>`;
    }).join('') || `<p class="ap-empty">No asset in this account matches. ${esc((list || []).length)} were read.</p>`;
    const more = shown.length > 200 ? `<p class="ap-muted ap-more">Showing the first 200 of ${shown.length}. Narrow the search to see the rest.</p>` : '';
    const counter = max ? `${chosen.length} of ${max} chosen` : `${chosen.length} chosen`;
    // Round 154: the popup is a shared panel (panels.js): its Close, Escape
    // from anywhere and a tap on the shade around it close it the way every
    // other panel closes; the builder hears "sept:panel-close" and gives
    // focus back to the slot's Add button.
    return `<div class="ap-overlay" data-ap-overlay="${esc(name)}">
      <div class="ap-panel" role="dialog" aria-modal="true" aria-label="${esc(title)}" data-panel>
        <header class="ap-panel-head">
          <div class="ap-panel-title"><strong>${esc(title)}</strong><span class="ap-muted">${counter}</span>${hint ? `<div class="ap-muted ap-panel-hint">${esc(hint)}</div>` : ''}</div>
          <button type="button" class="ap-close" data-ap-done data-panel-close aria-label="Close">×</button>
        </header>
        <div class="ap-search"><input type="search" data-ap-q value="${esc(query || '')}" placeholder="Search by name or asset id" autocomplete="off" aria-label="Search assets"></div>
        ${uploadRow(upload)}
        <div class="ap-grid">${cards}${more}</div>
        <footer class="ap-panel-foot"><button type="button" class="ap-done" data-ap-done>Done</button></footer>
      </div>
    </div>`;
  }

  global.SeptemberAssetPicker = {slot, overlay, thumb, dims, uploadRow};
})(typeof window !== 'undefined' ? window : this);
