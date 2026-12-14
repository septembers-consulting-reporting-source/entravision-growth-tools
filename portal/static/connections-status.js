/* The connections page: update each client's read state in place, without
   navigation, form replacement or scroll changes (Codex, round 126).
   Round 127: checks every 30 seconds only while a first read is outstanding
   (a page where everything has been read stays still), and a client's
   connections are named the way the page names them. */
(() => {
  const panel = document.querySelector('[data-connection-status-url]');
  if (!panel || panel.dataset.ready) return;
  panel.dataset.ready = 'true';
  const body = document.querySelector('[data-connection-rows]');
  const button = panel.querySelector('[data-check-connections]');
  const notice = panel.querySelector('[data-connection-notice]');
  let busy = false, stopped = false, waiting = panel.dataset.waiting === '1', timer, controller;
  const text = (tag, value) => {
    const el = document.createElement(tag);
    el.textContent = value;
    return el;
  };
  function clearPrivateRows() {
    body.replaceChildren();
    document.querySelectorAll('[data-connection-count]').forEach(el => { el.textContent = 'Unavailable'; });
  }
  function update(payload) {
    if (!Array.isArray(payload.clients) || !payload.states || !payload.counts || !payload.labels) {
      throw new Error('Unexpected response');
    }
    const allowed = new Set(payload.clients.map(c => c.slug));
    const rows = new Map([...body.children].map(row => [row.dataset.connectionClient, row]));
    rows.forEach((row, slug) => { if (!allowed.has(slug)) row.remove(); });
    let outstanding = false;
    for (const client of payload.clients) {
      let row = rows.get(client.slug);
      if (!row) {
        row = document.createElement('tr');
        row.dataset.connectionClient = client.slug;
        const name = row.insertCell();
        const link = document.createElement('a');
        // Round 146: in admin a client's name opens its page there (the tbody's data-client-base).
        link.href = (body.dataset.clientBase || '/c/') + encodeURIComponent(client.slug);
        name.append(link);
        row.insertCell(); row.insertCell();
        body.append(row);
      }
      row.cells[0].querySelector('a').textContent = client.name;
      const shown = Array.isArray(client.shown) ? client.shown : [];
      row.cells[1].replaceChildren(...(shown.length ? shown.map(s => text('div', s)) : [text('small', 'Nothing connected yet')]));
      const states = (payload.states[client.slug] || []).map(([platform, words, tone]) => {
        if (tone !== 'seen') outstanding = true;
        const el = text('div', (payload.labels[platform] || platform) + ': ' + words);
        el.className = 'ob-' + (['seen', 'wait'].includes(tone) ? tone : 'wait');
        return el;
      });
      row.cells[2].replaceChildren(...(states.length ? states : [text('small', 'Starts with the first connection')]));
    }
    document.querySelectorAll('[data-connection-count]').forEach(el => {
      const n = Number(payload.counts[el.dataset.connectionCount]) || 0;
      el.textContent = n ? `${n} client${n === 1 ? '' : 's'} connected` : 'Not connected yet';
      el.classList.toggle('ob-none', !n);
    });
    waiting = outstanding;
  }
  function schedule() {
    clearTimeout(timer);
    if (!stopped && waiting && !document.hidden) timer = setTimeout(check, 30000);
  }
  async function check() {
    if (busy || stopped || document.hidden) return;
    busy = true;
    button.disabled = true;
    notice.textContent = 'Checking…';
    controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(panel.dataset.connectionStatusUrl, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        headers: {Accept: 'application/json'}
      });
      if ([401, 403, 404].includes(response.status) || response.redirected) {
        stopped = true;
        clearPrivateRows();
        notice.textContent = 'Access changed. Sign in again or reopen your workspace.';
        return;
      }
      if (!response.ok) throw new Error('Could not check');
      update(await response.json());
      notice.textContent = waiting ? 'Updates here every 30 seconds while a first read is outstanding.'
        : 'Every connection has been read at least once.';
    } catch (_) {
      if (!stopped) notice.textContent = 'Could not check right now. What is shown may be out of date. Try again.';
    } finally {
      clearTimeout(timeout);
      busy = false;
      button.disabled = stopped;
      controller = null;
      schedule();
    }
  }
  button.addEventListener('click', check);
  document.addEventListener('visibilitychange', () => { if (document.hidden) clearTimeout(timer); else if (waiting) check(); });
  window.addEventListener('pagehide', () => { stopped = true; clearTimeout(timer); if (controller) controller.abort(); });
  window.addEventListener('pageshow', event => { if (event.persisted) { stopped = false; if (waiting) check(); } });
  schedule();
})();
