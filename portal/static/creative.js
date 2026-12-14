/* Round 9 built the wizard; round 12 dresses it as the Loom's Add
   creative dialog. Drop many files, the server says what each one IS,
   the destinations offered are the ones that kind can actually reach
   (an image never sees the YouTube route), video names its unlisted
   step, and one Send walks every selected file-and-channel pair with an
   honest per-item result. No framework; the dialog is house styled. */
(function () {
  'use strict';
  if (window.septCreativeWizard) return; window.septCreativeWizard = true;

  const KIND_LABEL = {image: 'IMG', video: 'VID', html: 'HTML'};
  const KIND_NAME = {image: 'Image', video: 'Video', html: 'HTML'};
  const CHANNEL_LABEL = {gads: 'Google Ads', meta: 'Meta', youtube: 'YouTube'};
  const esc = x => String(x == null ? '' : x).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  function payload() {
    const el = document.getElementById('creative-channels');
    return el ? JSON.parse(el.textContent) : null;
  }

  function boot() {
    const button = document.querySelector('[data-upload-wizard]');
    const data = payload();
    if (!button || !data || button.dataset.wired) return;
    button.dataset.wired = '1';
    button.addEventListener('click', () => open(data));
  }

  function open(data) {
    const state = {files: [], step: 1, pushing: false, results: []};
    const dialog = document.createElement('dialog');
    dialog.className = 'gx-upload';
    dialog.addEventListener('close', () => dialog.remove());
    dialog.addEventListener('cancel', e => {
      if (state.pushing) e.preventDefault();
    });
    document.body.append(dialog);

    const csrf = data.csrf;
    const base = '/c/' + encodeURIComponent(data.slug) + '/creative';

    function post(url, options) {
      options = options || {};
      options.method = 'POST'; options.credentials = 'same-origin';
      options.headers = Object.assign({'X-CSRF-Token': csrf},
                                      options.headers || {});
      return fetch(url, options).then(r =>
        r.json().then(j => ({ok: r.ok, body: j})));
    }

    // Which channels a file reaches = the server's answer for its kind,
    // intersected with what is actually connected.
    function available(channel) {
      if (channel === 'youtube') return data.channels.youtube;
      return !!data.channels[channel];
    }
    function eligibleChannels() {
      const set = new Set();
      state.files.forEach(f => (f.channels || []).forEach(c => set.add(c)));
      return ['youtube', 'gads', 'meta'].filter(c => set.has(c));
    }
    function filesFor(channel) {
      return state.files.filter(f => (f.channels || []).includes(channel));
    }
    function selected() {
      return ['youtube', 'gads', 'meta'].filter(c =>
        available(c) && state['sel_' + c] !== false &&
        eligibleChannels().includes(c));
    }

    const STEP_SUB = {1: 'Library first. Account destinations second.',
                      2: 'Choose account destinations.',
                      3: 'The YouTube step, named before anything moves.',
                      4: 'Review the delivery plan.'};

    function render() {
      let body = '';
      if (state.step === 1) body = stepFiles();
      if (state.step === 2) body = stepChannels();
      if (state.step === 3) body = stepVideo();
      if (state.step === 4) body = stepSend();
      dialog.innerHTML =
        `<div class="gx-modal-head"><div><h2>Add creative</h2>` +
        `<p>${STEP_SUB[state.step]} <span class="muted">Step ${state.step} of 4.</span></p></div>` +
        `<button type="button" class="gx-icon-btn" data-act="close" aria-label="Close">&times;</button></div>` +
        `<div class="gx-upload-body">${body}</div>` +
        `<div class="gx-modal-foot">${foot()}</div>` +
        `<p class="cw-status" role="status" data-status hidden></p>`;
      wire();
      if (!dialog.open) dialog.showModal();
    }

    function foot() {
      const done = state.step === 4 && !state.pushing &&
        state.results.length >= plan().length && plan().length > 0;
      let left = state.step > 1 && !state.pushing && !done
        ? `<button class="btn ghost" data-act="back">Back</button>` : '<span></span>';
      let right = '';
      if (state.step === 1)
        right = `<button class="btn" data-act="next" ${state.files.some(f => f.id) ? '' : 'disabled'}>Continue &rarr;</button>`;
      else if (state.step < 4)
        right = `<button class="btn" data-act="next">Continue &rarr;</button>`;
      else if (done)
        right = `<button class="btn" data-act="finish">Done</button>`;
      else
        right = `<button class="btn" data-act="publish" ${plan().length && !state.pushing ? '' : 'disabled'}>` +
                `Send to ${selected().length} channel${selected().length === 1 ? '' : 's'}</button>`;
      return left + right;
    }

    function fileRow(f) {
      const icon = f.kind ? KIND_LABEL[f.kind] : '&hellip;';
      const sub = f.error ? `<small class="err">${esc(f.error)}</small>`
        : f.kind === 'html' ? `<small>${KIND_NAME[f.kind]} &middot; library only for now (the platforms gate HTML5 behind their own programs)</small>`
        : f.kind ? `<small>${KIND_NAME[f.kind]} &middot; ${(f.channels || []).map(c => CHANNEL_LABEL[c]).join(', ') || 'library only'}</small>`
        : `<small>uploading&hellip;</small>`;
      return `<div class="gx-file-row"><span class="gx-file-icon">${icon}</span>` +
        `<span><b>${esc(f.name)}</b>${sub}</span></div>`;
    }

    function stepFiles() {
      return `<div class="gx-drop" data-drop tabindex="0">` +
        `<h3>Your creative starts here.</h3>` +
        `<p>Drop a mixed batch, or pick files. The library decides what ` +
        `each file is from its own bytes.</p>` +
        `<input type="file" multiple data-files ` +
        `accept="image/jpeg,image/png,video/mp4,video/quicktime,text/html,.html"></div>` +
        state.files.map(fileRow).join('') +
        `<p class="gx-inline-note">Files are saved to the September library at ` +
        `this first step. Closing this window stops distribution but does not ` +
        `remove files already saved to the library.</p>`;
    }

    function stepChannels() {
      const rows = eligibleChannels().map(c => {
        const n = filesFor(c).length;
        const on = available(c);
        const extra = c === 'youtube' && data.channels.youtube_channel
          ? ` (${esc(data.channels.youtube_channel)})` : '';
        const why = on ? `${n} of ${state.files.length} file${state.files.length === 1 ? '' : 's'} can go here`
          : c === 'youtube' ? 'connect a YouTube channel from the library first'
          : 'not connected for this client';
        return `<label class="gx-channel${on ? '' : ' off'}">` +
          `<input type="checkbox" data-channel="${c}" ${on ? '' : 'disabled'} ` +
          `${on && state['sel_' + c] !== false ? 'checked' : ''}>` +
          `<span><b>${CHANNEL_LABEL[c]}${extra}</b><small>${why}</small></span></label>`;
      }).join('');
      return `<p class="small">Eligible files only. An image never goes ` +
        `through YouTube; nothing here changes what serves anywhere.</p>` +
        (rows || `<p class="empty">Nothing uploaded reaches a channel; HTML stays in the library.</p>`);
    }

    function stepVideo() {
      const videos = state.files.filter(f => f.kind === 'video');
      const wantsTube = selected().includes('youtube') ||
                        selected().includes('gads');
      if (!videos.length || !wantsTube) { state.step = 4; return stepSend(); }
      return `<p><b>${videos.length} video${videos.length === 1 ? '' : 's'}</b> will land on ` +
        `<b>${esc(data.channels.youtube_channel || 'the connected channel')}</b> as ` +
        `<b>unlisted</b>: not listed, searchable or on the channel page, but ` +
        `anyone who has the link can watch it. ` +
        `Google Ads video is a YouTube reference, so a Google Ads selection ` +
        `rides this step.</p>` +
        `<p class="gx-inline-note">The upload targets the connected channel only; ` +
        `nothing publishes to the channel page.</p>`;
    }

    function plan() {
      const jobs = [];
      state.files.forEach(f => {
        if (!f.id) return;
        const wants = selected().filter(c => (f.channels || []).includes(c));
        if (f.kind === 'video') {
          const tube = wants.includes('youtube') || wants.includes('gads');
          if (tube) jobs.push({f, channel: 'youtube'});
          if (wants.includes('gads')) jobs.push({f, channel: 'gads'});
          if (wants.includes('meta')) jobs.push({f, channel: 'meta'});
        } else if (f.kind === 'image') {
          wants.forEach(c => jobs.push({f, channel: c}));
        }
      });
      return jobs;
    }

    function planLabel(j) {
      if (j.channel === 'youtube') return `${esc(j.f.name)} &rarr; YouTube unlisted`;
      if (j.channel === 'gads' && j.f.kind === 'video')
        return `${esc(j.f.name)} &rarr; Google Ads video asset`;
      if (j.channel === 'gads') return `${esc(j.f.name)} &rarr; Google Ads asset library`;
      return `${esc(j.f.name)} &rarr; Meta asset library`;
    }

    function stepSend() {
      const jobs = plan();
      const rows = jobs.map((j, i) => {
        const r = state.results[i];
        const status = r ? (r.ok ? ' &mdash; &#10003; ' + esc(r.message || 'done')
                                 : ' &mdash; &#10007; ' + esc(r.message || 'refused'))
                         : (state.pushing ? ' &mdash; &hellip;' : '');
        return `<div class="gx-check-plan">${planLabel(j)}<span class="muted">${status}</span></div>`;
      }).join('');
      const htmls = state.files.filter(f => f.kind === 'html');
      return (rows || `<div class="gx-check-plan">Everything stays in the library. No account deliveries selected.</div>`) +
        (htmls.length && rows ? htmls.map(f =>
          `<div class="gx-check-plan">${esc(f.name)} &rarr; library only</div>`).join('') : '') +
        `<p class="gx-inline-note">Sending an asset does not launch an ad: ` +
        `every delivery stays behind the master write switch, and every ` +
        `result below is what the server actually said.</p>`;
    }

    function status(text) {
      const el = dialog.querySelector('[data-status]');
      if (el) { el.hidden = !text; el.textContent = text || ''; }
    }

    function uploadAll(files) {
      Array.from(files).forEach(file => {
        const entry = {name: file.name, kind: '', id: '', channels: []};
        state.files.push(entry);
        render();
        const body = new FormData();
        body.append('file', file);
        post(base + '/upload', {body})
          .then(out => {
            if (out.ok) Object.assign(entry, out.body);
            else entry.error = out.body.message || 'refused';
            render();
          })
          .catch(() => { entry.error = 'the upload did not answer'; render(); });
      });
    }

    function publishAll() {
      const jobs = plan();
      state.pushing = true; state.results = []; render();
      const step = i => {
        if (i >= jobs.length) {
          state.pushing = false; render();
          status('Finished. Every result above is what actually happened.');
          return;
        }
        const j = jobs[i];
        const url = j.f.kind === 'video'
          ? `${base}/video/${encodeURIComponent(j.f.id)}/push/${j.channel}`
          : `${base}/push/${encodeURIComponent(j.f.id)}/${j.channel}`;
        post(url).then(out => {
          state.results.push({ok: out.ok, message: out.body.message});
          render(); step(i + 1);
        }).catch(() => {
          state.results.push({ok: false, message: 'did not answer'});
          render(); step(i + 1);
        });
      };
      step(0);
    }

    function wire() {
      dialog.querySelectorAll('[data-act]').forEach(b => {
        b.addEventListener('click', () => {
          const act = b.dataset.act;
          if (act === 'close') dialog.close();
          if (act === 'finish') {
            dialog.close();
            if (window.gxToast) window.gxToast(
              'Delivery finished. The library reflects every real result.');
            location.reload();
          }
          if (act === 'back') {
            let t = state.step - 1;
            const vids = state.files.some(f => f.kind === 'video');
            const tube = selected().includes('youtube') || selected().includes('gads');
            if (t === 3 && !(vids && tube)) t = 2;   // the skipped video step stays skipped
            state.step = Math.max(1, t); render();
          }
          if (act === 'next') { state.step = Math.min(4, state.step + 1); render(); }
          if (act === 'publish') publishAll();
        });
      });
      dialog.querySelectorAll('[data-channel]').forEach(box => {
        box.addEventListener('change', () => {
          state['sel_' + box.dataset.channel] = box.checked;
        });
      });
      const input = dialog.querySelector('[data-files]');
      if (input) input.addEventListener('change', () => uploadAll(input.files));
      const drop = dialog.querySelector('[data-drop]');
      if (drop) {
        ['dragover', 'dragenter'].forEach(ev => drop.addEventListener(ev, e => {
          e.preventDefault(); drop.classList.add('hot');
        }));
        ['dragleave', 'drop'].forEach(ev => drop.addEventListener(ev, e => {
          e.preventDefault(); drop.classList.remove('hot');
        }));
        drop.addEventListener('drop', e => {
          if (e.dataTransfer && e.dataTransfer.files.length)
            uploadAll(e.dataTransfer.files);
        });
      }
    }

    render();
  }

  document.addEventListener('turbo:load', boot);
  if (document.readyState !== 'loading') boot();
  else document.addEventListener('DOMContentLoaded', boot);
})();
