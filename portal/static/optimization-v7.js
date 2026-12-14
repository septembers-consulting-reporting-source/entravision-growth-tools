/* Optimization v7: the two tools, the selection, and the inline negative editor.

   Round 75. Codex's approved interaction, wired to the live account, with the
   round 74 grounding kept inside it rather than beside it.

   Their packet validated a negative's text length, its match type and a
   numeric destination id. Nothing checked that the negative had anything to do
   with the query, and nothing stopped a person selecting every row, including
   the converting ones, and adding all of them as negatives. Selecting the
   header checkbox did exactly that in their own preview.

   So the editor carries three things their version does not. A converting
   query is flagged before it can be negated. A negative overlapping a phrase
   the business listed as valuable is flagged the same way. And the impact of
   each change is rendered as a panel with its own figures rather than a
   sentence, because a person approving a change to a live account should be
   able to read what it does. */
(function (global) {
  'use strict';
  // Round 517: the interface arrives in the page's opt-main frame after first
  // paint, so it boots when that frame loads as well as at once (a direct
  // visit to the frame's own page, or an older page that drew it inline).
  function boot() {
  var root = document.querySelector('.opt');
  if (!root || root.__optBooted) return;
  root.__optBooted = true;

  var cfg = root.querySelector('#opt-config') || {dataset: {}};
  var slug = cfg.dataset.slug || '';
  var csrf = cfg.dataset.csrf || '';
  var base = '/c/' + slug + '/optimize';
  var selected = new Set();
  var queue = [];
  var destinations = null;
  var editorState = null;
  var busy = false;

  function $(sel) { return root.querySelector(sel); }
  /* Round 665 (circles audit Oct 31, rank 18): a behavior set in script
     overrides the stylesheet's reduced motion rule, so every scroll here asks
     the person's setting first and jumps when they asked for less motion. */
  function motion() {
    try {
      return global.matchMedia && global.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
    } catch (e) { return 'auto'; }
  }
  function $$(sel) { return Array.prototype.slice.call(root.querySelectorAll(sel)); }
  function node(tag, cls, txt) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt !== undefined && txt !== null) n.textContent = txt;
    return n;
  }
  function money(v) {
    return typeof v === 'number' && isFinite(v)
      ? v.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})
      : 'unknown';
  }
  function num(v) {
    return typeof v === 'number' && isFinite(v)
      ? v.toLocaleString(undefined, {maximumFractionDigits: 2}) : 'unknown';
  }
  function toast(message) {
    var box = $('#toast');
    if (!box) return;
    box.textContent = message;
    box.classList.add('show');
    setTimeout(function () { box.classList.remove('show'); }, 4000);
  }
  function post(path, body) {
    if (['/analyze-batch','/analyze-keywords','/keyword-inspect','/auction-import','/generate-copy','/batch-copy','/audit-page'].includes(path)
        && cfg.dataset.windowStart && cfg.dataset.windowEnd) {
      body.window = {start:cfg.dataset.windowStart,end:cfg.dataset.windowEnd};
    }
    return fetch(base + path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () {
        throw new Error('The request did not complete.');
      }).then(function (d) {
        if (!r.ok) {
          var err = new Error(d.error || 'The request did not complete.');
          err.data = d;
          throw err;
        }
        return d;
      });
    });
  }

  /* ------------------------------------------------------------- the tabs */
  function showTool(which) {
    ['congruence', 'keywords', 'terms'].forEach(function (name) {
      var panel = $('#' + name), tab = $('#' + name + '-tab');
      if (panel) panel.hidden = name !== which;
      if (tab) tab.setAttribute('aria-selected', String(name === which));
      if (tab) tab.tabIndex = name === which ? 0 : -1;
    });
  }
  $$('[data-jump]').forEach(function (b) {
    b.onclick = function () { showTool(b.dataset.jump); };
    b.onkeydown = function (e) {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
      e.preventDefault();
      var tools = ['congruence','keywords','terms'], index = tools.indexOf(b.dataset.jump);
      var next = tools[e.key === 'Home' ? 0 : e.key === 'End' ? 2 : (index + (e.key === 'ArrowLeft' ? 2 : 1)) % 3];
      showTool(next); $('#' + next + '-tab').focus({preventScroll:true});
    };
  });

  /* ------------------------------------------- the decision card evidence */
  function showEvidence(which) {
    $$('[data-evidence]').forEach(function (b) {
      b.classList.toggle('selected', b.dataset.evidence === which);
    });
    var body = $('#evidence-body');
    if (!body) return;
    var tables = $$('#congruence .term-table');
    var index = ['coverage', 'urls', 'terms', 'qs'].indexOf(which);
    body.replaceChildren();
    // The row is a two column grid: the index, then everything else. Three
    // children put the paragraph in the 23px column, one word per line.
    var item = node('div', 'evidence-item');
    var text = node('div');
    text.append(node('strong', null, ({
      coverage: 'Ad groups whose copy misses their keywords',
      urls: 'Ad groups splitting one intent across pages',
      terms: 'Spend on queries no headline says',
      qs: 'Keywords with a low quality score'
    })[which] || ''), node('p', null, 'The table below carries every row this '
      + 'was counted from. Nothing here is an estimate.'));
    item.append(node('b', null, String(index + 1)), text);
    body.append(item);
    if (tables[index]) tables[index].scrollIntoView({behavior: motion(), block: 'nearest'});
  }
  $$('[data-evidence]').forEach(function (b) {
    b.onclick = function () { showEvidence(b.dataset.evidence); };
  });
  if ($('#evidence-body')) showEvidence('coverage');

  /* ------------------------------------------------- search and filtering */
  var filter = 'all';
  function rowVerdict(tr) {
    var tag = tr.querySelector('.tag');
    return tag ? tag.textContent.trim() : '';
  }
  // Sum Google micros as integers, then round once. Selection is separate from filters.
  function summaryMoney(micros) {
    var cents=(micros+5000n)/10000n, whole=cents/100n;
    return ((cfg.dataset.currency || '')+' '+whole.toLocaleString('en-US')+'.'+String(cents%100n).padStart(2,'0')).trim();
  }
  function updateSummary(kind, rows) {
    var panel=root.querySelector('[data-analysis-summary="'+kind+'"]');
    if(!panel) return;
    var unavailable=panel.dataset.unavailable==='true', visible=rows.filter(function(r){return !r.hidden;});
    var count={converted:0,zero:0,unknown:0}, total=0n, zero=0n, converted=0n, unknown=0n, missing=0, missingZero=0;
    function cost(r) {return /^\d+$/.test(r.dataset.costMicros || '') ? BigInt(r.dataset.costMicros) : null;}
    visible.forEach(function(r){
      var raw=r.dataset.conversions, n=raw==='' || raw===undefined ? NaN : Number(raw);
      var kind=!Number.isFinite(n)||n<0?'unknown':n>0?'converted':'zero', m=cost(r);count[kind]++;
      if(m===null){missing++;if(kind==='zero')missingZero++;}
      else {total+=m;if(kind==='zero')zero+=m;else if(kind==='converted')converted+=m;else unknown+=m;}
    });
    function put(key,value){var el=panel.querySelector('[data-summary="'+key+'"]');if(el)el.textContent=value;}
    put('converted',unavailable?'--':count.converted);put('zero',unavailable?'--':count.zero);
    put('total',unavailable||missing?'--':summaryMoney(total));put('zeroSpend',unavailable||missingZero?'--':summaryMoney(zero));
    put('scope',unavailable?'Read unavailable':visible.length+' of '+rows.length+' loaded '+(kind==='keywords'?'keyword rows':'search term rows')+' · displayed date window'+(panel.dataset.capped==='true'?' · PARTIAL SUBTOTAL: read capped at 5,000 rows':''));
    var hero=root.querySelector('[data-summary-hero="'+kind+'"]');if(hero)hero.textContent=unavailable?'--':visible.length;
    put('reconcile',unavailable?'The report did not return usable data. No zero total is implied.':
      summaryMoney(converted)+' with conversions + '+summaryMoney(zero)+' with zero conversions + '+summaryMoney(unknown)+' with unknown conversions = '+summaryMoney(total)+' known spend. '+
      count.unknown+' rows have unknown conversions. '+missing+' rows have unavailable spend.'+(missing?' The full total is withheld.':'')+
      ' Components and total are independently rounded to cents; rounding can create a one-cent display difference.');
    var picked=rows.filter(function(r){return !!r.querySelector('input[type="checkbox"]:checked');});
    var selectedSpend=0n, selectedMissing=false;
    picked.forEach(function(r){var m=cost(r);if(m===null)selectedMissing=true;else selectedSpend+=m;});
    var selection=panel.querySelector('[data-summary="selection"]');
    if(selection){selection.hidden=!picked.length;selection.textContent=picked.length+' selected · '+(selectedMissing?'spend unavailable':summaryMoney(selectedSpend))+' selected spend · '+picked.filter(function(r){return r.hidden;}).length+' outside these filters. Actions include those hidden selections; cards show only filtered rows.';}
  }
  function applyFilter() {
    var q = ($('#term-search') || {value: ''}).value.toLowerCase();
    var campaign = ($('#term-campaign') || {}).value || '';
    var group = ($('#term-group') || {}).value || '';
    var keyword = ($('#term-keyword') || {}).value || '';
    $$('#term-table tbody tr').forEach(function (tr) {
      var text = [tr.dataset.term, tr.dataset.campaignLabel, tr.dataset.groupLabel].join(' ').toLowerCase();
      var known = tr.dataset.conversions !== '' && Number.isFinite(Number(tr.dataset.conversions));
      var converted = known && Number(tr.dataset.conversions) > 0;
      var ok = (filter === 'all' || (filter === 'Keep' ? converted : known && Number(tr.dataset.conversions) === 0))
        && (!campaign || tr.dataset.campaign === campaign)
        && (!group || tr.dataset.adgroup === group)
        && (!keyword || Array.from(tr.querySelectorAll('[data-keyword-ref]')).some(function(b){return b.dataset.keywordRef === keyword;}))
        && (!q || text.indexOf(q) >= 0);
      tr.hidden = !ok;
    });
    selectionSummary();
  }
  function fillScope(select, values, label) {
    if (!select) return;
    var previous = select.value;
    select.replaceChildren(new Option(label, ''));
    Array.from(values).sort(function (a, b) { return a[1].localeCompare(b[1]); })
      .forEach(function (pair) { select.add(new Option(pair[1], pair[0])); });
    if (values.has(previous)) select.value = previous;
  }
  function scopeGroups() {
    var values = new Map(), campaign = ($('#term-campaign') || {}).value || '';
    $$('#term-table tbody tr').forEach(function (tr) {
      if (tr.dataset.adgroup && (!campaign || tr.dataset.campaign === campaign))
        values.set(tr.dataset.adgroup, tr.dataset.groupLabel || tr.dataset.adgroup);
    });
    fillScope($('#term-group'), values, 'All ad groups');
  }
  var campaigns = new Map();
  $$('#term-table tbody tr').forEach(function (tr) {
    if (tr.dataset.campaign) campaigns.set(tr.dataset.campaign, tr.dataset.campaignLabel);
  });
  fillScope($('#term-campaign'), campaigns, 'All campaigns'); scopeGroups();
  if ($('#term-campaign')) $('#term-campaign').onchange = function () { scopeGroups(); applyFilter(); };
  if ($('#term-group')) $('#term-group').onchange = applyFilter;
  if ($('#term-keyword')) $('#term-keyword').onchange = applyFilter;
  if ($('#term-search')) $('#term-search').oninput = applyFilter;
  $$('[data-term-filter]').forEach(function (b) {
    b.onclick = function () {
      filter = b.dataset.termFilter;
      $$('[data-term-filter]').forEach(function (x) {
        x.classList.toggle('selected', x === b);
      });
      applyFilter();
    };
  });

  /* ------------------------------------------------------- row selection */
  /* Round 76, from Codex: a query is identified by its ad group AND its text,
     never by its text alone. The same query runs in as many ad groups as
     target it, so a row id that is only the query would send an analysis or a
     negative to whichever one happened to come back first. */
  function rowFor(id) {
    return $$('#term-table tbody tr').filter(function (tr) {
      return tr.dataset.rowId === id;
    })[0];
  }
  function rowFacts(id) {
    var tr = rowFor(id);
    if (!tr) return {id: id};
    var cells = tr.querySelectorAll('td');
    return {id: id, term: tr.dataset.term || '',
            adGroupId: tr.dataset.adgroup || '',
            campaignId: tr.dataset.campaign || '',
            conversions: parseFloat(tr.dataset.conversions) || 0,
            spend: (cells[2] || {}).textContent.trim(),
            verdict: rowVerdict(tr)};
  }
  function refreshSelectionBar() {
    var bar = $('#term-selection-bar');
    if (!bar) return;
    bar.replaceChildren();
    bar.hidden = selected.size === 0;
    if (!selected.size) return;
    var count = node('span', null, selected.size + ' selected');
    count.id = 'selection-summary'; bar.append(count);
    var actions = node('div');
    var analyse = node('button', 'button primary',
      'Analyse against business context');
    analyse.onclick = function () { runAnalysis(Array.from(selected)); };
    analyse.disabled = busy || selected.size > 20;
    analyse.title = selected.size > 20 ? 'Select up to 20 queries per analysis run.' : '';
    var add = node('button', 'button', 'Add as negatives');
    add.onclick = openEditor;
    var clear = node('button', 'button', 'Clear selection');
    clear.onclick = function () {
      selected.clear();
      $$('[data-term-select]').forEach(function (b) { b.checked = false; });
      var head = $('#select-visible');
      if (head) head.checked = false;
      closeEditor();
      refreshSelectionBar();
    };
    actions.append(analyse, add, clear);
    bar.append(actions);
    var status = node('p', 'sn-status', '');
    status.id = 'analysis-status';
    bar.append(status);
    selectionSummary();
  }
  function selectionSummary() {
    var rows = $$('#term-table tbody tr');
    var visible = rows.filter(function (r) { return !r.hidden; });
    var eligible = visible.filter(function (r) { return r.dataset.adgroup; });
    var checked = eligible.filter(function (r) { return selected.has(r.dataset.rowId); }).length;
    var hidden = rows.filter(function (r) { return r.hidden && selected.has(r.dataset.rowId); }).length;
    var head = $('#select-visible');
    if (head) { head.checked = eligible.length > 0 && checked === eligible.length;
      head.indeterminate = checked > 0 && checked < eligible.length;
      head.disabled = busy || !eligible.length; }
    if ($('#selection-summary')) $('#selection-summary').textContent = selected.size + ' selected'
      + (hidden ? ' · ' + hidden + ' outside this filter; actions include them' : '')
      + (selected.size > 20 ? ' · select 20 or fewer to analyse' : '');
    if ($('#term-filter-status')) $('#term-filter-status').textContent = visible.length
      + ' of ' + rows.length + ' search term rows shown'
      + (visible.length ? '' : '. No queries match these filters.');
    rows.forEach(function (r) { r.classList.toggle('is-selected', selected.has(r.dataset.rowId)); });
    updateSummary('terms',rows);
  }
  function bindChecks() {
    $$('[data-term-select]').forEach(function (box) {
      box.onchange = function () {
        if (box.disabled) { box.checked = !box.checked; return; }
        if (box.checked) selected.add(box.dataset.termSelect);
        else selected.delete(box.dataset.termSelect);
        // Changing the selection discards the editor rather than leaving a
        // half edited change attached to rows that are no longer chosen.
        closeEditor();
        refreshSelectionBar();
      };
    });
    var head = $('#select-visible');
    if (head) head.onchange = function () {
      if (head.disabled) { head.checked = !head.checked; return; }
      $$('[data-term-select]').forEach(function (box) {
        if (box.disabled || box.closest('tr').hidden) return;
        box.checked = head.checked;
        if (head.checked) selected.add(box.dataset.termSelect);
        else selected.delete(box.dataset.termSelect);
      });
      closeEditor();
      refreshSelectionBar();
    };
  }
  bindChecks();
  selectionSummary();

  /* ----------------------------------------------- the inline negative editor */
  /* Round 77: one editor, shared with Manage. It was written here and it is
     now in negative-actions.js, because two copies of a surface that writes to
     a live account is two places for a guard to be missing from. */
  var editor = null;

  function closeEditor() {
    if (editor && !editor.close()) return false;
    editor = null;
    return true;
  }
  function setBusy(on) {
    busy = on;
    $$('[data-term-select]').forEach(function (el) { el.disabled = on || !el.closest('tr').dataset.adgroup; });
    var head = $('#select-visible');
    if (head) head.disabled = on;
    var bar = $('#term-selection-bar');
    if (bar) bar.querySelectorAll('button').forEach(function (el) {
      el.disabled = on;
    });
    if (!on) refreshSelectionBar();
    selectionSummary();
  }
  /* Round 1036 (circles audit Dec 5, rank 9): negative-actions.js is no longer
     in the page shell, because the editor only opens after a click (or a link
     that names queries). The first open asks for it once; the controls stay
     busy while it loads, so a double click cannot open two editors, and a load
     that fails says so in the editor's place and is asked for again on the next
     click. */
  var editorLoading = false;
  function openEditor() {
    var host = $('#term-negative-editor');
    if (!host) return;
    if (editorLoading) return;
    if (!global.SeptemberNegativeActions) {
      editorLoading = true;
      setBusy(true);
      loadOnDemand('/static/negative-actions.js', function () {
        return !!global.SeptemberNegativeActions;
      }, function (ok) {
        editorLoading = false;
        /* Review of round 1036 (N6): the page this click came from may have
           been left while the script loaded; a box no longer in the page is
           never opened. */
        if (!host.isConnected) return;
        setBusy(false);
        if (ok) { openEditor(); return; }
        host.replaceChildren(node('p', 'sn-guard', 'The negative editor could not be loaded. '
          + 'Choose Add as negatives again to retry.'));
      });
      return;
    }
    var rows = Array.from(selected).map(function (id) {
      var facts = rowFacts(id);
      // Round 132 (L36): the search term follow up this row is, so the
      // change comes back to it (the server checks the pointer).
      return {source: id, term: facts.term, adGroupId: facts.adGroupId,
              campaignId: facts.campaignId, conversions: facts.conversions,
              verdict: facts.verdict,
              origin: facts.adGroupId ? {kind: 'search_term', key: id} : null};
    });
    editor = global.SeptemberNegativeActions.open(host, rows, {
      slug: slug, csrf: csrf,
      onLock: setBusy,
      onClose: function () { editor = null; }
    });
  }

  /* ------------------------------------------------ the analysis job */
  /* Round 76, from Codex: opening the page should not cost one model call per
     row, and the reasoning should not be thrown away after it is shown. The
     analysis is an explicit job over the queries a person selected, stored
     against the client, the run and the context version it was frozen at, and
     read back on every later page load. A context edit marks what is stored
     stale rather than rewriting the explanation that was actually given. */
  var stored = {};

  function structuredWhy(held) {
    var box = node('div', 'why-analysis');
    var result = held.result || {};
    if (result.state !== 'complete') {
      box.append(node('div', 'sn-unknown', result.reason || result.error
        || 'This query was not analysed.'));
      return box;
    }
    if (held.stale) {
      box.append(node('div', 'sn-unknown', (held.staleReasons || ['Business context changed']).join('; ')
        + '. Historical result under version ' + held.contextVersion + '; run again before using it.'));
    }
    box.append(node('p', 'why-verdict', result.recommendation || ''));
    box.append(node('p', null, result.why || ''));
    var evidence = node('details', 'reason-evidence');
    evidence.append(node('summary', null, 'Business context and supporting evidence'));
    Object.keys(result.context || {}).forEach(function (field) {
      var line = node('p', 'cite');
      line.append(node('b', null, field + ': '),
        document.createTextNode(String(result.context[field])));
      evidence.append(line);
    });
    (result.evidence_quotes || []).forEach(function (q) {
      var line = node('p', 'cite');
      line.append(node('b', null, 'Quoted: '),
        document.createTextNode('"' + q.quote + '"'));
      evidence.append(line);
    });
    box.append(evidence);
    if (held.source) box.append(node('small', null, 'Source window: '
      + held.source.start + ' to ' + held.source.end));
    var proposal = result.negativeProposal;
    if (proposal) {
      var p = node('div', 'sn-note');
      p.append(node('strong', null, 'Proposed negative: ' + proposal.negative.text
        + ' (' + proposal.negative.matchType + ')'),
        node('p', null, 'Because ' + proposal.basis.field + ' says "'
          + proposal.basis.quote + '", and the query contains "'
          + proposal.trigger + '".'));
      box.append(p);
    }
    /* Round 132 (L24, L36): the reviewed findings this run read, and the
       ones it cited. A finding is context; it never grounds a negative. */
    var used = held.knowledgeUsed || result.knowledge_used || [];
    var cited = held.knowledgeCited || result.knowledge_cited || [];
    if (used.length) {
      var know = node('div', 'why-knowledge');
      know.append(node('strong', null, cited.length
        ? 'Relied on ' + cited.length + ' reviewed finding' + (cited.length === 1 ? '' : 's') + ' about this account'
        : 'Read ' + used.length + ' reviewed finding' + (used.length === 1 ? '' : 's') + ' and cited none'));
      used.forEach(function (k) {
        var line = node('p', 'cite');
        line.append(node('b', null, (cited.indexOf(k.id) >= 0 ? 'Cited' : 'Read') + ' \u00b7 '
          + (k.status || '') + ': '), document.createTextNode(String(k.claim || '')));
        know.append(line);
      });
      box.append(know);
    }
    box.append(node('small', null, 'Run ' + (held.runId || '').slice(0, 8)
      + ' \u00b7 context version ' + held.contextVersion
      + ' \u00b7 ' + (held.generatedAt || '').slice(0, 10)));
    return box;
  }

  function paintStored() {
    Object.keys(stored).forEach(function (id) {
      if (id.startsWith('keyword:')) {
        var why = root.querySelector('[data-keyword-why="'+CSS.escape(id.slice(8))+'"]');
        if (why) {
          why.replaceChildren(structuredWhy(stored[id]));
          var tag=why.closest('tr').querySelector('.tag'), result=stored[id].result || {};
          if(tag) tag.textContent=!stored[id].stale && result.state==='complete' && result.recommendation ? result.recommendation : 'Review';
        }
        return;
      }
      var cell = root.querySelector('[data-why-for="' + CSS.escape(id) + '"]');
      if (!cell) return;
      cell.replaceChildren(structuredWhy(stored[id]));
      var tr = rowFor(id);
      if (tr && stored[id].stale) {
        var original = tr.querySelector('.tag');
        if (original) original.textContent = 'Review';
      }
      if (tr && stored[id].result && stored[id].result.recommendation) {
        var tag = tr.querySelector('.tag');
        if (tag && !stored[id].stale && stored[id].result.state === 'complete') {
          tag.textContent = stored[id].result.recommendation;
        }
      }
    });
    applyFilter();
  }

  function loadStored() {
    var query = cfg.dataset.windowStart && cfg.dataset.windowEnd
      ? '?start=' + encodeURIComponent(cfg.dataset.windowStart) + '&end=' + encodeURIComponent(cfg.dataset.windowEnd) : '';
    fetch(base + '/analysis' + query).then(function (r) {
      if (!r.ok) throw new Error('Stored analysis could not be read. Reload to retry.');
      /* Round 924: an answer that is not JSON gets the same sentence, never the browser's parse error. */
      return r.json().catch(function () { throw new Error('Stored analysis could not be read. Reload to retry.'); }); })
      .then(function (d) {
        if (d.error) return;
        stored = d.items || {};
        paintStored();
        loadFollowUps();
      }).catch(function (e) { toast(e.message); });
  }

  /* Round 132 (L35, L36): each row's follow up, from the Brain's scheduled
     pass: its state, a link to its drawer, and the last measured result of
     the change made about it (observed before and after, never proven
     lift). An unread list shows nothing rather than a guess. */
  function followChip(item) {
    var box = node('div', 'why-follow');
    var a = node('a', 'lp-open');
    a.href = item.href;
    a.setAttribute('data-loop', item.loop);
    a.setAttribute('data-loop-title', item.title || 'Follow up');
    a.append(node('span', 'lp-chip', item.label || item.state || ''), node('span', null, ' Follow up'));
    box.append(a);
    if (item.lastMeasured && item.lastMeasured.sentence) {
      box.append(node('small', null, 'Last measured: ' + item.lastMeasured.sentence));
    } else if (item.readback === 'pending') {
      box.append(node('small', null, 'Applied; reading it back from the account.'));
    } else if (item.measurement === 'scheduled' || item.measurement === 'provisional') {
      box.append(node('small', null, 'Applied and read back; measuring it before and after.'));
    }
    return box;
  }
  function loadFollowUps() {
    fetch(base + '/follow-ups', {credentials: 'same-origin'}).then(function (r) {
      return r.ok ? r.json() : {items: {}};
    }).then(function (d) {
      Object.keys((d && d.items) || {}).forEach(function (id) {
        var item = d.items[id];
        var cell = item.kind === 'keyword'
          ? root.querySelector('[data-keyword-why="' + CSS.escape(item.key) + '"]')
          : root.querySelector('[data-why-for="' + CSS.escape(item.key) + '"]');
        if (!cell) return;
        var old = cell.querySelector('.why-follow');
        if (old) old.remove();
        cell.append(followChip(item));
      });
    }).catch(function () { /* the follow ups stay on the Brain */ });
  }
  loadStored();

  /* Round 132: a follow up's approved path opens here. ?negative=<ad group:
     query> selects that query and opens the negative editor with it as the
     origin; ?fix=autotag prepares the Manage approval for auto tagging (the
     setup check S4); ?origin= on a reach follow up rides with the bid
     modifier form of its campaign. Each is a prepared review: nothing is
     sent until a person approves it. */
  var params = new URLSearchParams(global.location ? global.location.search : '');
  /* Round 142: grouped review opens the editor on several queries at once
     (?negative= repeated, one per term). Each keeps its own job, approval
     and write; a query not loaded for these dates is said, not guessed. */
  var wantedKeys = params.getAll('negative').filter(Boolean).slice(0, 50);
  if (wantedKeys.length) {
    var found = 0, missing = 0;
    wantedKeys.forEach(function (key) {
      var wantedRow = rowFor(key);
      if (wantedRow && wantedRow.dataset.adgroup) {
        selected.add(wantedRow.dataset.rowId);
        var check = wantedRow.querySelector('[data-term-select]');
        if (check) check.checked = true;
        found += 1;
      } else {
        missing += 1;
      }
    });
    if (found) {
      showTool('terms');
      refreshSelectionBar();
      openEditor();
    }
    if (missing) {
      toast(found
        ? missing + ' of ' + wantedKeys.length + ' queries are not in the rows loaded for this date window, so the '
          + 'editor opened on the other ' + found + '.'
        : (wantedKeys.length === 1 ? 'That query is' : 'Those queries are')
          + ' not in the rows loaded for this date window, so the editor was not opened.');
    }
  }
  var FIXES = {
    autotag: {title: 'Turn on auto tagging',
              text: 'The setup audit found auto tagging off, so offline conversion imports and the person to ad '
                + 'join cannot work. This prepares one account setting, auto tagging on, through the Manage '
                + 'approval. Nothing is sent to Google Ads until you approve it.',
              plan: {action: 'update-account', autoTagging: true},
              origin: {kind: 'setup', key: 'audit:S4:account'}}
  };
  /* Round 142: a native Google Ads lead action counted every conversion
     (T03). One per click, through the same approval; an action imported
     from GA4 is refused before Google is asked (its count lives in GA4). */
  var countId = params.get('action') || '', countName = params.get('name') || '';
  if (/^[0-9]{1,20}$/.test(countId)) {
    FIXES.counting = {title: 'Count ' + (countName || 'this lead action') + ' once per click',
      text: 'The audit found this lead action counting every conversion, so one person who submits twice counts '
        + 'twice. This prepares one conversion action setting, one per click, through the Manage approval. '
        + 'Reported conversions drop from the day it applies, and the timeline marks it as a measurement change. '
        + 'Nothing is sent to Google Ads until you approve it.',
      plan: {action: 'set-counting', id: countId, countingType: 'ONE_PER_CLICK'},
      origin: {kind: 'setup', key: 'audit:S3:' + countName}};
  }
  var fix = FIXES[params.get('fix') || ''];
  var fixHost = $('#approved-fix');
  if (fix && fixHost) {
    fixHost.hidden = false;
    fixHost.replaceChildren(node('h2', null, fix.title), node('p', null, fix.text));
    var fixStatus = node('p', 'sn-status', '');
    var fixReview = node('button', 'button primary', 'Review with Google');
    var fixApply = node('button', 'button', 'Approve and apply');
    fixApply.disabled = true;
    var fixToken = null;
    function studio(body) {
      return fetch('/c/' + slug + '/studio/manage-change', {
        method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        body: JSON.stringify(body)
      }).then(function (r) {
        return r.json().catch(function () { throw new Error('The request did not complete.'); })
          .then(function (d) { if (!r.ok) throw new Error(d.error || 'The request did not complete.'); return d; });
      });
    }
    fixReview.onclick = function () {
      fixReview.disabled = true; fixApply.disabled = true; fixToken = null;
      fixStatus.textContent = 'Checking the change with Google\u2026';
      studio({plan: fix.plan, origin: fix.origin}).then(function (d) {
        if (d.approval && d.googleValidate && d.googleValidate.ok) {
          fixToken = d.approval; fixApply.disabled = false;
          fixStatus.textContent = 'Google validated this change. Awaiting your approval.';
        } else {
          fixStatus.textContent = 'Not validated: ' + ((d.compile && d.compile.error)
            || (d.googleValidate && d.googleValidate.error) || 'unavailable');
        }
      }).catch(function (e) { fixStatus.textContent = e.message; })
        .finally(function () { fixReview.disabled = false; });
    };
    fixApply.onclick = function () {
      var token = fixToken; fixToken = null; fixApply.disabled = true;
      if (!token) return;
      fixStatus.textContent = 'Applying\u2026';
      studio({approval: token}).then(function (d) {
        fixStatus.textContent = d && d.status === 'APPLIED'
          ? 'Applied to the account. Its follow up reads it back on the Brain\u2019s next pass, and the next '
            + 'setup audit closes it only if the account shows it.'
          : 'The account did not confirm this change. Check Google Ads before trying again.';
      }).catch(function (e) { fixStatus.textContent = 'Not applied: ' + e.message; });
    };
    fixHost.append(fixReview, fixApply, fixStatus);
    try { fixHost.scrollIntoView({behavior: motion(), block: 'start'}); } catch (e) { /* older engines */ }
  }
  var reachOrigin = params.get('origin'), reachCampaign = params.get('campaign') || '';
  if (reachOrigin && /^[0-9]{1,20}$/.test(reachCampaign)) {
    Array.prototype.slice.call(document.querySelectorAll('form[action$="/optimize/bid-modifiers"]'))
      .forEach(function (form) {
        var cid = form.querySelector('input[name="campaign_id"]');
        if (!cid || cid.value !== reachCampaign || form.querySelector('input[name="origin"]')) return;
        var hidden = document.createElement('input');
        hidden.type = 'hidden'; hidden.name = 'origin'; hidden.value = reachOrigin;
        form.append(hidden);
        var details = form.closest('details');
        if (details) { details.open = true; try { details.scrollIntoView({block: 'start'}); } catch (e) { /* older engines */ } }
      });
  }

  function runAnalysis(ids) {
    if (busy) return;
    if (ids.length > 20) { toast('Select up to 20 queries per analysis run.'); return; }
    var rows = ids.map(rowFacts).filter(function (f) { return f.adGroupId; });
    var status = $('#analysis-status');
    if (!rows.length) {
      if (status) status.textContent = 'These queries carry no ad group, so '
        + 'they cannot be analysed. That happens when the live read did not '
        + 'answer and the table fell back to the recorded warehouse rows.';
      return;
    }
    if (status) status.textContent = 'Analysing ' + rows.length
      + ' queries against your saved business context\u2026';
    else toast('Analysing ' + rows.length + ' queries\u2026');
    setBusy(true);
    post('/analyze-batch', {rows: rows.map(function (f) {
      return {term: f.term, adGroupId: f.adGroupId};
    })}).then(function (d) {
      (d.results || []).forEach(function (result) {
        var changedWindow = cfg.dataset.windowStart && d.source
          && (cfg.dataset.windowStart !== d.source.start || cfg.dataset.windowEnd !== d.source.end);
        stored[result.id] = {result: result, contextVersion: d.contextVersion,
                             runId: d.runId, generatedAt: new Date().toISOString(),
                             source: d.source, stale: !!changedWindow,
                             staleReasons: changedWindow ? ['Analysis window differs from this dashboard window'] : []};
      });
      paintStored();
      if (status) status.textContent = 'Analysed ' + (d.results || []).length
        + ' queries under context version ' + d.contextVersion + '.';
      toast('Analysis stored against this client.');
    }).catch(function (e) {
      if (status) status.textContent = e.message; else toast(e.message);
    }).finally(function () { var message = status && status.textContent;
      setBusy(false); if ($('#analysis-status')) $('#analysis-status').textContent = message || ''; });
  }

  $$('.term-open').forEach(function (b) {
    b.onclick = function () { inspect(b.dataset.rowId); };
  });
  function inspect(id) {
    var facts = rowFacts(id);
    drawer('QUERY DECISION', function (body) {
      body.append(node('h2', null, facts.term));
      body.append(node('p', null, 'Spend ' + facts.spend + ' \u00b7 '
        + num(facts.conversions) + ' conversions recorded in this window.'));
      if (facts.adGroupId) {
        body.append(node('p', 'cite', 'Ad group ' + facts.adGroupId
          + ' \u00b7 campaign ' + facts.campaignId));
        var matchingAds = node('button', 'button', 'Inspect ads in this ad group');
        matchingAds.onclick = function () {
          if ($('.ml-legacy')) $('.ml-legacy').open = true;
          $('#drawer').close(); showTool('congruence');
          loadAccount(function () {
            var campaign = (accountTree || []).find(function (c) { return c.id === facts.campaignId; });
            var group = campaign && (campaign.adGroups || []).find(function (g) { return g.id === facts.adGroupId; });
            if (!group) { copyStatus('This ad group was not returned under the current ad status filter. No other group was selected.'); return; }
            $('#pick-campaign').value = facts.campaignId; $('#pick-campaign').onchange();
            $('#pick-adgroup').value = facts.adGroupId; $('#pick-adgroup').onchange();
            $('#copy-studio').scrollIntoView({behavior: motion(), block:'start'});
            $('#pick-ad').focus({preventScroll:true});
            copyStatus('Choose an ad from ' + group.name + ' to inspect its full copy and landing page.');
          });
        };
        body.append(matchingAds);
      }
      body.append(node('h3', null, 'Grounded analysis'));
      if (stored[id]) {
        body.append(structuredWhy(stored[id]));
      } else {
        body.append(node('p', null, 'This query has not been analysed against '
          + 'your business context yet.'));
      }
      if (!facts.adGroupId) {
        body.append(node('div', 'sn-unknown', 'This row has no ad group, so it '
          + 'cannot be analysed. One query runs in as many ad groups as target '
          + 'it, and the analysis never guesses which.'));
        return;
      }
      var run = node('button', 'button primary', 'Run against business context');
      run.onclick = function () {
        run.disabled = true;
        runAnalysis([id]);
        var dlg = $('#drawer');
        if (dlg && typeof dlg.close === 'function') dlg.close();
      };
      body.append(run);
    });
  }

  /* ------------------------------------------------- the drawer and queue */
  function drawer(kicker, fill) {
    var dlg = $('#drawer');
    if (!dlg) return;
    $('#drawer-kicker').textContent = kicker;
    var body = $('#drawer-body');
    body.replaceChildren();
    fill(body);
    if (typeof dlg.showModal === 'function') dlg.showModal();
    else dlg.setAttribute('open', '');
  }
  if ($('#close-drawer')) $('#close-drawer').onclick = function () {
    var dlg = $('#drawer');
    if (typeof dlg.close === 'function') dlg.close();
    else dlg.removeAttribute('open');
  };
  /* Round 83 (Jefe): "the informatiion is not popping up". It did not. This
     used to look for the saved context form further down the page and scroll
     to it, and a client with no context saved had no form on the page at all,
     so it opened a panel whose whole content was a sentence saying the form
     was somewhere below. The dialog is rendered on this page now and
     business-context.js opens it, so the chip and the button on the Google Ads
     board do the same thing. This only takes over if that dialog is absent. */
  $$('[data-context]').forEach(function (b) {
    b.onclick = function () {
      if (document.getElementById('context-dialog')) return;
      var form = document.querySelector('form[action$="/optimize/context"]');
      if (form) { form.scrollIntoView({behavior: motion(), block: 'start'}); return; }
      drawer('BUSINESS CONTEXT', function (body) {
        body.append(node('h2', null, 'Business context'),
          node('p', null, 'No business context is saved for this client yet, '
            + 'and the form could not be opened. Reload the page.'));
      });
    };
  });
  $$('[data-queue]').forEach(function (b) {
    b.onclick = function () {
      queue.push(b.dataset.queue);
      $('#queue-count').textContent = String(queue.length);
      toast('Added to the review queue. Nothing has been sent to Google.');
    };
  });
  $$('[data-review]').forEach(function (b) {
    b.onclick = function () {
      drawer('REVIEW QUEUE', function (body) {
        body.append(node('h2', null, 'Review queue'));
        if (!queue.length) {
          body.append(node('p', null, 'Nothing queued in this session. The queue '
            + 'is a working list on this page and is not saved.'));
          return;
        }
        queue.forEach(function (item) {
          body.append(node('div', 'queue-item', item));
        });
        body.append(node('p', null, 'This queue is a working list on this page '
          + 'and is not saved. Negative keyword changes go through the editor '
          + 'and Google validation, not through here.'));
      });
    };
  });


  /* ------------------------------------------------ the copy workspace */
  /* Round 79 put the drafts in Google's named slots and gave a responsive
     search ad a way to be written from here.

     Round 80 (Jefe, carrying his own outside review): "retrieve every existing
     headline and description, display the complete current set, let the user
     add, edit, reorder, pin, or remove individual assets, submit the complete
     resulting set, warn clearly when assets were removed, re-read the ad
     immediately before validation to detect stale edits."

     All of that follows from one fact about Google's API that the round 79
     panel could only describe after the fact: an ad update replaces the whole
     headline and description set. If the thing being submitted is the whole
     set, then the whole set is what a person has to be editing. So the search
     ad surface is no longer a view of what a run drafted. It is the ad: every
     asset it currently holds, in the order it holds them, with its pins, and
     the drafts sit beside it as suggestions to be taken or left.

     One honest caveat is on the screen rather than only here. The order is the
     order the ad stores and it is NOT a serving order. Google assembles the
     combinations itself and only a pin constrains where an asset can appear.
     Reordering is for the person reading the list. */
  var copyPageId = null;
  var copyDrafts = null;
  var copyApproval = null;
  var copyEpoch = 0;                    // bumped whenever an approval is retired
  var adState = null;                 // the ad as last read, then as edited
  var dragFrom = null;

  var LIMITS = {headline: 30, description: 90, long_headline: 90,
                landing_page: 4000, image_direction: 300, video_direction: 300};
  var COUNTS = {headline: [3, 15], description: [2, 4]};
  var PINS = {
    headline: [['', 'No pin'], ['HEADLINE_1', 'Only in position 1'],
               ['HEADLINE_2', 'Only in position 2'],
               ['HEADLINE_3', 'Only in position 3']],
    description: [['', 'No pin'], ['DESCRIPTION_1', 'Only in position 1'],
                  ['DESCRIPTION_2', 'Only in position 2']]
  };
  /* PMax assets and landing page copy are still copied across by hand, so for
     those the named slots from round 79 stand. */
  var SLOTS = {
    pmax: [['headline', 'Headline 1'], ['headline', 'Headline 2'],
           ['headline', 'Headline 3'], ['long_headline', 'Long headline'],
           ['description', 'Description 1'],
           ['image_direction', 'Image direction'],
           ['video_direction', 'Video direction']],
    landing: [['landing_page', 'H1'], ['landing_page', 'Intro'],
              ['landing_page', 'Primary CTA'],
              ['landing_page', 'Product section'],
              ['landing_page', 'Proof section'], ['landing_page', 'FAQ'],
              ['landing_page', 'Final CTA'],
              ['landing_page', 'Meta title', 60],
              ['landing_page', 'Meta description', 155]]
  };
  var NOT_SERVED = {image_direction: 1, video_direction: 1};

  function copyStatus(message) {
    var line = $('#copy-status');
    if (line) line.textContent = message;
  }
  function format() {
    return ($('#copy-type') || {value: 'rsa'}).value;
  }

  /* ------------------------------------------------- picking the ad */
  /* Round 82 (Jefe): "making them search by the id is inconvenient nobody does
     that it should be by enabled paused, campaign, ad group, then ad."

     One read of the account, held here, and three selects over it. The ids
     still exist because Google needs them; they just stopped being something a
     person types. */
  var accountTree = null;

  function fill(select, items, placeholder) {
    select.replaceChildren();
    var blank = node('option', null, placeholder);
    blank.value = '';
    select.append(blank);
    items.forEach(function (item) {
      var option = node('option', null, item.name
        + (item.status === 'PAUSED' ? '  (paused)' : ''));
      option.value = item.id;
      select.append(option);
    });
    select.disabled = !items.length;
  }

  function pickedCampaign() {
    return (accountTree || []).filter(function (c) {
      return c.id === $('#pick-campaign').value;
    })[0] || null;
  }
  function pickedGroup() {
    var campaign = pickedCampaign();
    return campaign ? (campaign.adGroups || []).filter(function (g) {
      return g.id === $('#pick-adgroup').value;
    })[0] || null : null;
  }
  function pickedAd() {
    var group = pickedGroup();
    return group ? (group.ads || []).filter(function (a) {
      return a.id === $('#pick-ad').value;
    })[0] || null : null;
  }

  function loadAccount(then) {
    var statuses = [];
    if ($('#pick-enabled').checked) statuses.push('ENABLED');
    if ($('#pick-paused').checked) statuses.push('PAUSED');
    if (!statuses.length) {
      $('#pick-status').textContent = 'Pick at least one status. Nothing was '
        + 'read, rather than everything.';
      return;
    }
    $('#pick-load').disabled = true;
    $('#pick-status').textContent = 'Reading the account\u2026';
    post('/ad-index', {status: statuses.join(',')}).then(function (d) {
      accountTree = d.campaigns || [];
      fill($('#pick-campaign'), accountTree, accountTree.length
        ? 'All campaigns / choose one for a single ad' : 'No campaigns match that status');
      fill($('#pick-adgroup'), [], 'Pick a campaign');
      fill($('#pick-ad'), [], 'Pick an ad group');
      $('#pick-status').textContent = d.adCount + ' responsive search ad'
        + (d.adCount === 1 ? '' : 's') + ' across ' + accountTree.length
        + ' campaign' + (accountTree.length === 1 ? '' : 's') + '. '
        + (d.capped ? 'The read hit its cap, so this is not every ad. '
                    : '') + (d.note || '');
      renderBatch();
      if (then) then();
    }).catch(function (e) {
      $('#pick-status').textContent = e.message;
    }).finally(function () { $('#pick-load').disabled = false; });
  }

  if ($('#pick-load')) $('#pick-load').onclick = function () { loadAccount(); };
  ['#pick-enabled', '#pick-paused'].forEach(function (sel) {
    if ($(sel)) $(sel).onchange = function () {
      if (accountTree) loadAccount();
    };
  });

  if ($('#pick-campaign')) $('#pick-campaign').onchange = function () {
    var campaign = pickedCampaign();
    fill($('#pick-adgroup'), campaign ? campaign.adGroups : [],
         campaign ? 'Pick an ad group' : 'Pick a campaign');
    fill($('#pick-ad'), [], 'Pick an ad group');
    chosen();
    renderBatch();
  };
  if ($('#pick-adgroup')) $('#pick-adgroup').onchange = function () {
    var group = pickedGroup();
    fill($('#pick-ad'), group ? group.ads : [],
         group ? 'Pick an ad' : 'Pick an ad group');
    chosen();
    renderBatch();
  };
  if ($('#pick-ad')) $('#pick-ad').onchange = function () { chosen(); };

  var pendingMessageAssets=null;
  document.addEventListener('message-match:edit-ad', function (event) {
    if (!root.isConnected) return;
    var r=event.detail || {};pendingMessageAssets=r.assetProposal?{adId:String(r.adId),adGroupId:String(r.adGroupId),...r.assetProposal}:null;
    var legacy=$('.ml-legacy'); if(legacy) legacy.open=true;
    $('[data-match-view="analysis"]')?.click();
    loadAccount(function () {
      $('#pick-campaign').value=r.campaignId;
      $('#pick-campaign').onchange();
      $('#pick-adgroup').value=r.adGroupId;
      $('#pick-adgroup').onchange();
      $('#pick-ad').value=r.adId;
      $('#copy-type').value='rsa';
      chosen();
      $('#copy-studio').scrollIntoView({behavior: motion(),block:'start'});
    });
  });

  /* The hidden ids are what everything downstream already speaks. */
  function chosen() {
    var group = pickedGroup(), ad = pickedAd();
    $('#copy-adgroup').value = group ? group.id : '';
    $('#copy-ad').value = ad ? ad.id : '';
    adState = null;
    copyApproval = null;
    copyEpoch += 1;                     // Round 1021 (Codex C1015-1): another ad retires the approval
    capturedPage = null;
    copyPageId = null;
    if ($('#audit-run')) $('#audit-run').disabled = true;
    if (ad) {
      loadAd();
      if (ad.urlCount === 1) {
        capturePage();
      } else {
        pageStatus('This ad carries ' + (ad.urlCount || 'no')
          + ' final URLs, so there is no single page to read. Paste the page '
          + 'below, or fix the ad.');
      }
    } else {
      renderDrafts();
    }
  }

  /* ------------------------------------------------- reading the page */
  var capturedPage = null;

  function pageStatus(message) {
    var line = $('#copy-page-status');
    if (line) line.textContent = message;
    var ready = !!(capturedPage && capturedPage.html !== false);
    var audit = $('#audit-run');
    if (audit) audit.disabled = !ready;
    /* Round 85: the audit's own status line never moved off "pick the ad",
       so a reader who had just read a page still saw an instruction rather
       than the state. It says what it holds now. */
    var note = $('#audit-status');
    if (note && ready) {
      note.textContent = 'Holding ' + (capturedPage.final_url || 'the page')
        + ', read at '
        + String(capturedPage.fetched_at || '').slice(0, 19).replace('T', ' ')
        + '. Audit this page reads that HTML, not a live request.';
    }
  }

  function capturePage(then) {
    var ad = pickedAd();
    var payload = ad ? {adGroupId: $('#copy-adgroup').value,
                        adId: $('#copy-ad').value}
                     : {url: ($('#copy-url') || {value: ''}).value.trim()};
    pageStatus('Reading the page the ad points at\u2026');
    return post('/capture-page', payload).then(function (d) {
      capturedPage = d;
      copyPageId = d.id;
      var moved = d.final_url && d.final_url !== d.url;
      pageStatus('Read ' + d.final_url + ' \u00b7 status ' + d.status
        + ' \u00b7 ' + Math.round((d.bytes || 0) / 1024) + ' KB \u00b7 '
        + (d.fetched_at || '').slice(0, 19).replace('T', ' ')
        + (moved ? ' \u00b7 redirected from ' + d.url : '')
        + (d.truncated ? ' \u00b7 the page was longer than the cap and was cut'
                       : ''));
      if (then) then();
    }).catch(function (e) {
      capturedPage = null;
      pageStatus('Not read: ' + e.message + ' Paste the page below instead.');
    });
  }

  if ($('#copy-capture')) $('#copy-capture').onclick = function () {
    capturePage();
  };

  if ($('#copy-save-page')) $('#copy-save-page').onclick = function () {
    pageStatus('Saving what you pasted\u2026');
    post('/page-evidence', {url: $('#copy-url').value,
                            text: $('#copy-page-text').value})
      .then(function (d) {
        copyPageId = d.id;
        capturedPage = {id: d.id, html: false};
        pageStatus('Saved. Recorded as text you supplied at '
          + (d.observed_at || '').slice(0, 19) + ', not as a capture, so the '
          + 'page audit cannot run on it.');
      }).catch(function (e) { pageStatus(e.message); });
  };

  /* ------------------------------------------------- drafting in bulk */
  /* Round 82 (Jefe): "it should be able to create drafts of the ad copy in mass
     nobody has time to go one by one if their is a problem." */
  var batchPicked = new Set();

  function batchCandidates() {
    var campaign = pickedCampaign(), group = pickedGroup();
    var out = [];
    (campaign ? [campaign] : accountTree || []).forEach(function (c) {
      (c.adGroups || []).forEach(function (g) {
        if (group && g.id !== group.id) return;
        (g.ads || []).forEach(function (a) {
          out.push({campaign: c.name, adGroup: g.name, adGroupId: g.id,
                    adId: a.id, name: a.name, status: a.status,
                    urlCount: a.urlCount});
        });
      });
    });
    return out;
  }

  function renderBatch() {
    var box = $('#pick-batch');
    if (!box) return;
    box.replaceChildren();
    if (!accountTree) return;
    var rows = batchCandidates();
    if (!rows.length) return;
    var bar = node('div', 'batch-bar');
    bar.append(node('strong', null, 'Draft in bulk'));
    /* The list follows the picker, so it should say what it is currently
       looking at rather than leaving someone to work it out from the count. */
    var campaign = pickedCampaign(), group = pickedGroup();
    bar.append(node('small', null, group ? 'Ads in ' + group.name
      : campaign ? 'Ads in ' + campaign.name
      : 'Every ad in the account'));
    var count = node('small', null, '');
    bar.append(count);
    var all = node('button', 'button', 'Select all ' + rows.length);
    all.type = 'button';
    var run = node('button', 'button primary', 'Draft the selected');
    run.type = 'button';
    run.disabled = true;
    bar.append(all, run);
    box.append(bar);

    var list = node('div', 'batch-list');
    rows.forEach(function (row) {
      var line = node('label', 'batch-row');
      var tick = document.createElement('input');
      tick.type = 'checkbox';
      tick.checked = batchPicked.has(row.adGroupId+':'+row.adId);
      tick.onchange = function () {
        if (tick.checked) { batchPicked.add(row.adGroupId+':'+row.adId); } else { batchPicked.delete(row.adGroupId+':'+row.adId); }
        mark();
      };
      var body = node('div');
      body.append(node('span', null, row.name));
      body.append(node('small', null, row.campaign + ' \u00b7 ' + row.adGroup
        + (row.urlCount === 1 ? '' : ' \u00b7 ' + (row.urlCount || 'no')
           + ' final URLs, so its page cannot be read')));
      line.append(tick, body, node('span', 'tag', row.status === 'PAUSED'
        ? 'Paused' : 'Enabled'));
      list.append(line);
    });
    box.append(list);
    var results = node('div', 'batch-result');
    results.id = 'batch-result';
    box.append(results);

    function mark() {
      var n = rows.filter(function (r) { return batchPicked.has(r.adGroupId+':'+r.adId); }).length;
      count.textContent = n ? n + ' selected \u00b7 up to 20 per run'
                            : 'Nothing selected';
      run.disabled = !n || n > 20;
      if (n > 20) {
        count.textContent = n + ' selected. One run takes at most 20, so '
          + 'narrow it down.';
      }
    }
    all.onclick = function () {
      if (rows.length > 20) { toast('Filter to 20 ads or fewer, or select ads individually.'); return; }
      rows.forEach(function (r) { batchPicked.add(r.adGroupId+':'+r.adId); });
      renderBatch();
    };
    run.onclick = function () {
      var picked = rows.filter(function (r) { return batchPicked.has(r.adGroupId+':'+r.adId); });
      run.disabled = true;
      results.replaceChildren(node('p', 'sn-status', 'Drafting ' + picked.length
        + ' ads. Each one reads its own page, so this takes a moment\u2026'));
      post('/batch-copy', {ads: picked}).then(function (d) {
        results.replaceChildren();
        var head = node('p', 'sn-status', (d.done || []).length + ' drafted, '
          + (d.failed || []).length + ' did not, from '
          + d.pagesCaptured + ' page'
          + (d.pagesCaptured === 1 ? '' : 's') + ' read.');
        results.append(head);
        (d.failed || []).forEach(function (row) {
          var line = node('div', 'sn-guard', row.ad + ' in ' + row.adGroup
            + ': ' + row.error);
          results.append(line);
        });
        (d.done || []).forEach(function (row) {
          results.append(node('div', 'sn-note', row.ad + ' in ' + row.adGroup
            + ': ' + row.drafts + ' drafts. ' + row.finding));
        });
        loadStored();
        toast((d.done || []).length + ' ads drafted and saved. Reload to refresh the Master Analysis table.');
      }).catch(function (e) {
        results.replaceChildren(node('div', 'sn-guard', e.message));
      }).finally(function () { run.disabled = false; });
    };
    mark();
  }

  function overLimit() {
    return $$('#copy-editor .copy-count.over').length > 0;
  }

  function assetRow(list, kind, index) {
    var asset = list[index];
    var cell = node('div', 'copy-slot asset-row');
    cell.draggable = true;
    cell.dataset.index = String(index);
    cell.ondragstart = function (event) {
      dragFrom = index;
      cell.classList.add('dragging');
      if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
    };
    cell.ondragend = function () { cell.classList.remove('dragging'); };
    cell.ondragover = function (event) { event.preventDefault(); };
    cell.ondrop = function (event) {
      event.preventDefault();
      if (dragFrom === null || dragFrom === index) return;
      list.splice(index, 0, list.splice(dragFrom, 1)[0]);
      dragFrom = null;
      renderDrafts();
    };

    var head = node('div', 'asset-head');
    head.append(node('b', null, (kind === 'headline' ? 'Headline ' : 'Description ')
      + (index + 1)));
    var tools = node('div', 'asset-tools');
    function tool(label, title, enabled, act) {
      var button = node('button', 'asset-tool', label);
      button.type = 'button';
      button.title = title;
      button.setAttribute('aria-label', title);
      button.disabled = !enabled;
      button.onclick = act;
      tools.append(button);
      return button;
    }
    tool('↑', 'Move up', index > 0, function () {
      list.splice(index - 1, 0, list.splice(index, 1)[0]);
      renderDrafts();
    });
    tool('↓', 'Move down', index < list.length - 1, function () {
      list.splice(index + 1, 0, list.splice(index, 1)[0]);
      renderDrafts();
    });
    tool('×', 'Remove from the ad', list.length > COUNTS[kind][0],
      function () { list.splice(index, 1); renderDrafts(); });
    head.append(tools);
    cell.append(head);

    var field = document.createElement(kind === 'headline' ? 'input' : 'textarea');
    field.id = 'copy-asset-' + kind + '-' + index;
    field.value = asset.text;
    if (kind === 'description') field.rows = 2;
    var count = node('small', 'copy-count', '');
    field.oninput = function () {
      asset.text = field.value;
      measure();
      markApply();
    };
    function measure() {
      var limit = LIMITS[kind];
      count.textContent = field.value.length + ' of ' + limit
        + ' characters Google allows';
      count.classList.toggle('over', field.value.length > limit);
    }
    measure();

    var pin = document.createElement('select');
    pin.id = 'copy-pin-' + kind + '-' + index;
    pin.setAttribute('aria-label', 'Pin this ' + kind);
    PINS[kind].forEach(function (option) {
      var item = node('option', null, option[1]);
      item.value = option[0];
      pin.append(item);
    });
    pin.value = asset.pinnedField || '';
    pin.onchange = function () {
      asset.pinnedField = pin.value;
      renderDrafts();
    };
    cell.append(field, count, pin);
    if (asset.pinnedField) {
      cell.append(node('small', 'copy-why', 'Pinned assets are the only ones '
        + 'whose position is fixed. Everything else Google places itself.'));
    }
    return cell;
  }

  function assetSection(kind) {
    var list = kind === 'headline' ? adState.headlines : adState.descriptions;
    var range = COUNTS[kind];
    var box = node('section', 'asset-section');
    var head = node('div', 'asset-section-head');
    head.append(node('h3', null, kind === 'headline' ? 'Headlines' : 'Descriptions'));
    var counter = node('small', null, list.length + ' of ' + range[1]
      + ' · Google takes at least ' + range[0]);
    if (list.length < range[0] || list.length > range[1]) {
      counter.className = 'over';
    }
    head.append(counter);
    var add = node('button', 'button', 'Add ' + kind);
    add.type = 'button';
    add.disabled = list.length >= range[1];
    add.onclick = function () {
      list.push({text: '', pinnedField: ''});
      renderDrafts();
      var field = $('#copy-asset-' + kind + '-' + (list.length - 1));
      if (field) field.focus({preventScroll:true});
    };
    head.append(add);
    box.append(head);
    var grid = node('div', 'copy-slots');
    list.forEach(function (_, index) { grid.append(assetRow(list, kind, index)); });
    box.append(grid);
    return box;
  }

  /* The drafts, offered rather than imposed. A suggestion that silently became
     the ad would be the same mistake as an update that silently removed eight
     headlines.

     Round 81 (Jefe's copywriting standard): two angles per slot, side by side,
     each carrying its character count and how it did against his four
     directives. Two of those are checked against the words by the server. The
     third is the model's own answer and says so. Nothing is hidden for failing
     them, because the person writing the ad is the one who decides; a line
     that fails just says which test it failed and why. */
  function verdict(doctrine) {
    var box = node('div', 'doctrine');
    if (!doctrine) return box;
    function mark(ok, label, title) {
      var chip = node('span', 'dchip ' + (ok ? 'ok' : 'no'),
                      (ok ? '\u2713 ' : '\u2715 ') + label);
      chip.title = title;
      box.append(chip);
    }
    mark(doctrine.falsifiable, 'Falsifiable',
      'Checked against the words: a number, a timeframe or a contrast.');
    mark(doctrine.ownable, 'Only you could say it',
      'Checked against the words and your business context.');
    mark(doctrine.visualizable, 'Visual'
      + (doctrine.visual ? ': ' + doctrine.visual : ''),
      'This one is the model\u2019s own answer about its own line, not a check.');
    (doctrine.reasons || []).forEach(function (line) {
      box.append(node('small', 'dwhy', line));
    });
    return box;
  }

  function suggestions() {
    var box = node('section', 'asset-section');
    var made = (copyDrafts || []).filter(function (d) {
      return d.kind === 'headline' || d.kind === 'description';
    });
    if (!made.length) return null;
    var head = node('div', 'asset-section-head');
    head.append(node('h3', null, 'Suggested, from the last run'));
    head.append(node('small', null, 'Two angles per slot. Nothing here is in '
      + 'the ad until you add it.'));
    box.append(head);

    /* Grouped by the Google field each line is written for, so the two angles
       on Headline 1 sit beside each other rather than four rows apart. */
    var groups = [];
    made.forEach(function (draft) {
      var key = draft.kind + ':' + (draft.slot || 1);
      var group = groups.filter(function (g) { return g.key === key; })[0];
      if (!group) {
        group = {key: key, kind: draft.kind, slot: draft.slot || 1, items: []};
        groups.push(group);
      }
      group.items.push(draft);
    });
    groups.sort(function (a, b) {
      return a.kind === b.kind ? a.slot - b.slot : (a.kind === 'headline' ? -1 : 1);
    });

    groups.forEach(function (group) {
      var slotBox = node('div', 'suggestion-slot');
      slotBox.append(node('b', null,
        (group.kind === 'headline' ? 'Headline ' : 'Description ') + group.slot));
      var grid = node('div', 'copy-slots');
      group.items.sort(function (a, b) { return (a.variant || 1) - (b.variant || 1); });
      group.items.forEach(function (draft) {
        var list = draft.kind === 'headline' ? adState.headlines : adState.descriptions;
        var already = list.some(function (a) {
          return a.text.trim().toLowerCase() === draft.text.trim().toLowerCase();
        });
        var cell = node('div', 'copy-slot suggestion');
        var top = node('div', 'asset-head');
        top.append(node('b', null, 'Variant ' + (draft.variant || 1)));
        top.append(node('small', 'copy-count', draft.text.length + ' of '
          + LIMITS[draft.kind]));
        cell.append(top);
        cell.append(node('p', 'suggestion-text', draft.text));
        cell.append(verdict(draft.doctrine));
        if (draft.why) cell.append(node('small', 'copy-why', draft.why));
        (draft.evidence_quotes || []).forEach(function (q) {
          cell.append(node('p', 'cite', 'Quoted from ' + q.id + ': "' + q.quote + '"'));
        });
        /* A disabled button that still says "Add to the ad" is a button that
           looks broken. It says which of the three reasons it is. */
        var full = list.length >= COUNTS[draft.kind][1];
        var long = draft.text.length > LIMITS[draft.kind];
        var add = node('button', 'button',
          already ? 'Already in the ad'
          : long ? 'Over Google\u2019s limit'
          : full ? 'The ad is full at ' + COUNTS[draft.kind][1]
                   + '. Remove one first.'
          : 'Add to the ad');
        add.type = 'button';
        add.disabled = already || full || long;
        add.onclick = function () {
          list.push({text: draft.text, pinnedField: ''});
          renderDrafts();
        };
        cell.append(add);
        grid.append(cell);
      });
      slotBox.append(grid);
      box.append(slotBox);
    });
    return box;
  }

  /* ------------------------------------- PMax and landing page, as slots */
  function slotDrafts(kind) {
    var slots = SLOTS[kind] || [], byKind = {}, out = [], taken = {};
    (copyDrafts || []).forEach(function (d) {
      (byKind[d.kind] = byKind[d.kind] || []).push(d);
    });
    slots.forEach(function (slot) {
      var k = slot[0];
      taken[k] = taken[k] || 0;
      var draft = (byKind[k] || [])[taken[k]];
      taken[k] += 1;
      out.push({label: slot[1], kind: k, guide: slot[2] || 0,
                draft: draft || null});
    });
    return out;
  }

  function renderSlots(box, kind) {
    var filled = slotDrafts(kind);
    if (!filled.some(function (s) { return s.draft; })) {
      box.append(node('div', 'sn-unknown', 'The last run produced no drafts of '
        + 'this kind. Nothing is shown rather than something borrowed from '
        + 'another format.'));
      return;
    }
    var grid = node('div', 'copy-slots');
    filled.forEach(function (slot, index) {
      var cell = node('div', 'copy-slot');
      cell.append(node('b', null, slot.label));
      if (!slot.draft) {
        cell.append(node('div', 'sn-unknown', 'This run wrote nothing for this '
          + 'slot.'));
        grid.append(cell);
        return;
      }
      var field = document.createElement('textarea');
      field.id = 'copy-slot-' + index;
      field.value = slot.draft.text;
      field.rows = slot.kind === 'landing_page' ? 5
        : slot.kind in NOT_SERVED ? 3 : 2;
      var count = node('small', 'copy-count', '');
      function measure() {
        slot.draft.text = field.value;
        var length = field.value.length, limit = LIMITS[slot.kind] || 0;
        if (slot.kind in NOT_SERVED) {
          count.textContent = length + ' characters · a brief for whoever '
            + 'makes the creative, not text Google serves';
        } else if (slot.guide) {
          count.textContent = length + ' characters · search results '
            + 'usually cut this off past about ' + slot.guide;
        } else if (slot.kind === 'landing_page') {
          count.textContent = length + ' characters · page copy, so the '
            + 'limit is the page’s, not Google’s';
        } else {
          count.textContent = length + ' of ' + limit
            + ' characters Google allows';
        }
        count.classList.toggle('over', length > limit);
      }
      field.oninput = measure;
      cell.append(field, count);
      if (slot.draft.why) cell.append(node('small', 'copy-why', slot.draft.why));
      (slot.draft.evidence_quotes || []).forEach(function (q) {
        cell.append(node('p', 'cite', 'Quoted from ' + q.id + ': "' + q.quote + '"'));
      });
      grid.append(cell);
      measure();
    });
    box.append(grid);
  }

  /* ------------------------------------------------------ the whole panel */
  function renderDrafts() {
    var box = $('#copy-editor');
    if (!box) return;
    box.replaceChildren();
    var panel = $('#copy-apply-panel');
    if (panel) panel.replaceChildren();
    var kind = format();
    showInputs(kind);
    if (kind !== 'rsa') {
      if (!copyDrafts) {
        box.append(node('div', 'sn-unknown', 'Nothing has been generated for '
          + 'this yet. Save the landing page evidence, give the ids above, '
          + 'then generate.'));
      } else {
        renderSlots(box, kind);
      }
      renderApply(kind);
      var out = $('#export-copy');
      if (out) out.disabled = !copyDrafts;
      return;
    }
    if (!adState) {
      box.append(node('div', 'sn-unknown', 'Load the ad to see every headline '
        + 'and description it is carrying. Nothing is shown here until it has '
        + 'been read from the account.'));
      renderApply(kind);
      return;
    }
    var identity = node('div', 'asset-identity');
    identity.append(node('b', null, adState.name || ('Ad ' + adState.adId)));
    identity.append(node('span', null, (adState.campaign || 'Campaign unknown')
      + ' · ' + (adState.adGroup || 'Ad group unknown')));
    identity.append(node('span', null, (adState.finalUrls || []).join(', ')));
    box.append(identity);
    box.append(node('p', 'sn-note', adState.note || ''));
    box.append(assetSection('headline'));
    box.append(assetSection('description'));
    var offered = suggestions();
    if (offered) box.append(offered);
    renderApply(kind);
    var out2 = $('#export-copy');
    if (out2) out2.disabled = !copyDrafts;
  }

  function markApply() {
    var button = $('#copy-apply');
    if (button) button.disabled = overLimit() || !copyApproval;
    var warn = $('#copy-over');
    if (warn) warn.hidden = !overLimit();
    invalidate();
  }
  /* Any edit after a validation retires that validation, because the approval
     pins the operation it was given and the edit is no longer that operation. */
  function invalidate() {
    copyEpoch += 1;
    if (!copyApproval) return;
    copyApproval = null;
    var status = $('#copy-apply-status');
    if (status) {
      status.textContent = 'That edit retired the last validation. Review the '
        + 'change again.';
    }
    var results = $('#copy-apply-results');
    if (results) results.replaceChildren();
    var button = $('#copy-apply');
    if (button) { button.disabled = true; button.className = 'button'; }
    var review = $('#copy-review');
    if (review) review.className = 'button primary';
  }

  function renderApply(kind) {
    var panel = $('#copy-apply-panel');
    if (!panel) return;
    panel.replaceChildren();
    if (kind === 'landing') {
      panel.append(node('div', 'sn-note', 'Landing page copy is not a Google '
        + 'object, so there is nothing to apply here. Download it and give it '
        + 'to whoever edits the site.'));
      return;
    }
    if (kind === 'pmax') {
      panel.append(node('div', 'sn-note', 'Asset group text cannot be written '
        + 'from here yet, so these are copied into the asset group in Google Ads by '
        + 'hand. The image and video directions are briefs for whoever makes '
        + 'the creative and are never sent anywhere.'));
      return;
    }
    if (!adState) return;
    panel.append(node('h3', null, 'Add this set as a new paused ad'));
    panel.append(node('p', null, 'This adds a new paused ad beside the '
      + 'serving ad, in the same ad group with the same final URL, so the two '
      + 'can be compared. The serving ad is not changed. It compiles the new '
      + 'ad, asks Google to validate it, and waits for your approval. The '
      + 'serving ad is read once more at the moment you approve, and nothing '
      + 'is sent if somebody has edited it since.'));
    /* Round 1015: editing the serving ad in place is only ever a choice. */
    var replaceRow = node('label', 'sn-note');
    var replaceBox = node('input');
    replaceBox.type = 'checkbox'; replaceBox.id = 'copy-replace';
    replaceBox.onchange = function () {
      invalidate();
      modeLabels(replaceBox.checked ? 'replace' : 'new');
    };
    replaceRow.append(replaceBox, document.createTextNode(' Change the serving '
      + 'ad instead. Google replaces its whole set of headlines and '
      + 'descriptions, and there is nothing to compare with afterwards.'));
    panel.append(replaceRow);
    var warn = node('div', 'sn-guard', 'One or more assets are over '
      + 'Google’s limit. Trim them before this can be prepared.');
    warn.id = 'copy-over'; warn.hidden = true;
    panel.append(warn);
    var review = node('button', 'button primary', 'Review this change');
    review.id = 'copy-review';
    review.type = 'button';
    review.onclick = prepareAdEdit;
    var apply = node('button', 'button', 'Approve and add the new paused ad');
    apply.id = 'copy-apply'; apply.disabled = true; apply.type = 'button';
    apply.onclick = applyAdEdit;
    panel.append(review, apply);
    var status = node('p', 'sn-status', 'Edit the set above, then review.');
    status.id = 'copy-apply-status';
    var results = node('div', 'sn-results');
    results.id = 'copy-apply-results';
    panel.append(status, results);
    var over = overLimit();
    $('#copy-over').hidden = !over;
  }

  /* Round 1015 review: the heading and the approve button always name what
     the approval will do, set from the box before a review and from the
     server's answer (d.mode) after one. */
  function modeLabels(mode) {
    var panel = $('#copy-apply-panel');
    var head = panel ? panel.querySelector('h3') : null;
    if (head) head.textContent = mode === 'replace'
      ? 'Put this set into the serving ad' : 'Add this set as a new paused ad';
    var go = $('#copy-apply');
    if (go) go.textContent = mode === 'replace'
      ? 'Approve and apply to the serving ad' : 'Approve and add the new paused ad';
  }

  function submitted(kind) {
    var list = kind === 'headline' ? adState.headlines : adState.descriptions;
    return list.filter(function (a) { return a.text.trim(); })
      .map(function (a) {
        var out = {text: a.text.trim()};
        if (a.pinnedField) out.pinnedField = a.pinnedField;
        return out;
      });
  }

  function prepareAdEdit() {
    var status = $('#copy-apply-status'), results = $('#copy-apply-results');
    var headlines = submitted('headline'), descriptions = submitted('description');
    copyApproval = null;
    copyEpoch += 1;
    results.replaceChildren();
    $('#copy-apply').disabled = true;
    if (overLimit()) {
      status.textContent = 'Trim the assets over Google’s limit first.';
      return;
    }
    if (headlines.length < 3 || descriptions.length < 2) {
      status.textContent = 'Google takes at least three headlines and two '
        + 'descriptions on a responsive search ad.';
      return;
    }
    if (headlines.length > 15 || descriptions.length > 4) {
      status.textContent = 'Google takes at most fifteen headlines and four '
        + 'descriptions.';
      return;
    }
    $('#copy-review').disabled = true;
    var reviewEpoch = copyEpoch;         // Round 1023: a format switch during the review retires it too
    var reviewedState = adState;
    var reviewedAssets = JSON.stringify([headlines, descriptions]);
    var replaceBox = $('#copy-replace');
    var payload = {adGroupId: adState.adGroupId, adId: adState.adId,
                   fingerprint: adState.fingerprint,
                   headlines: headlines, descriptions: descriptions};
    var asked = replaceBox && replaceBox.checked ? 'replace' : 'new';
    if (asked === 'replace') payload.mode = 'replace';
    /* Round 1015 review: the choice cannot change while a review runs. */
    if (replaceBox) replaceBox.disabled = true;
    status.textContent = 'Reading the ad and asking Google to validate…';
    /* Round 1037 (circles audit Dec 5, rank 10): the server refuses a second
       new paused ad while an earlier one waits to be measured beside this
       serving ad (needsConfirm "second_candidate"; its words come back as the
       validation error below). One button sends the same review once more
       with confirm_second, only for this ad and this exact set. */
    var secondKey = adState.adGroupId + ':' + adState.adId + ':' + reviewedAssets;
    if (asked === 'new' && prepareAdEdit.second === secondKey) payload.confirm_second = true;
    prepareAdEdit.second = null;
    post('/copy-prepare', payload)
      .then(function (d) {
        if (d && d.needsConfirm === 'second_candidate' && !d.approval && reviewEpoch === copyEpoch) {
          var again = node('button', 'button', 'Review it as a second paused ad');
          again.type = 'button';
          again.onclick = function () { prepareAdEdit.second = secondKey; prepareAdEdit(); };
          results.append(again);
        }
        return d;
      })
      .then(function (d) {
        if (reviewEpoch !== copyEpoch || adState !== reviewedState
            || JSON.stringify([submitted('headline'), submitted('description')]) !== reviewedAssets) {
          status.textContent = 'The draft changed during review. Review the current draft again.';
          return;
        }
        var box = $('#copy-replace');
        var now = box && box.checked ? 'replace' : 'new';
        var got = d.mode === 'replace' ? 'replace' : (d.mode === 'new' ? 'new' : '');
        if (d.approval && (got !== asked || got !== now)) {
          status.textContent = 'The choice between a new paused ad and changing '
            + 'the serving ad does not match this review, so it was set aside. '
            + 'Review the change again.';
          return;
        }
        if (got) {
          modeLabels(got);
          results.append(got === 'replace' ? replacePanel(d.replaces) : addsPanel(d.adds));
        }
        if (d.approval && d.googleValidate && d.googleValidate.ok) {
          copyApproval = d.approval;
          status.textContent = got === 'replace'
            ? 'Google validated this change. Read what it replaces, then approve it.'
            : 'Google validated the new paused ad. Read what it adds, then approve it.';
          $('#copy-apply').disabled = false;
          $('#copy-apply').className = 'button primary';
          $('#copy-review').className = 'button';
        } else {
          status.textContent = 'Not validated: ' + (d.error
            || (d.compile && d.compile.error)
            || (d.googleValidate && d.googleValidate.error) || 'unavailable');
        }
      })
      .catch(function (e) { status.textContent = e.message; })
      .finally(function () {
        $('#copy-review').disabled = false;
        var box = $('#copy-replace');
        if (box) box.disabled = false;
      });
  }

  /* Round 1015: the default, a new paused ad beside the serving ad. */
  function addsPanel(adds) {
    var box = node('div', 'sn-impact');
    if (!adds) return box;
    box.append(node('h4', null, 'What this adds'));
    var grid = node('div', 'sn-grid');
    [['Headlines', adds.headlines], ['Descriptions', adds.descriptions]]
      .forEach(function (pair) {
        var cell = node('div');
        cell.append(node('dt', null, pair[0]), node('dd', null, String(pair[1])));
        grid.append(cell);
      });
    box.append(grid);
    var paths = [adds.path1, adds.path2].filter(function (p) { return p; });
    box.append(node('div', 'sn-note', paths.length
      ? 'Display path carried from the serving ad: ' + paths.join(' / ')
      : 'No display path is carried from the serving ad.'));
    box.append(node('small', null, adds.note || ''));
    return box;
  }

  /* Google replaces the whole set rather than adding to it. A person about to
     do that should see what disappears. */
  function replacePanel(replaces) {
    var box = node('div', 'sn-impact');
    if (!replaces) return box;
    box.append(node('h4', null, 'What this replaces in the ad'));
    var grid = node('div', 'sn-grid');
    [['Headlines now', replaces.headlinesNow],
     ['Headlines after', replaces.headlinesAfter],
     ['Descriptions now', replaces.descriptionsNow],
     ['Descriptions after', replaces.descriptionsAfter]].forEach(function (pair) {
      var cell = node('div');
      cell.append(node('dt', null, pair[0]), node('dd', null, String(pair[1])));
      grid.append(cell);
    });
    box.append(grid);
    var removed = (replaces.headlinesRemoved || [])
      .concat(replaces.descriptionsRemoved || []);
    if (removed.length) {
      box.append(node('div', 'sn-guard', removed.length
        + (removed.length === 1 ? ' asset is removed from this ad'
                                : ' assets are removed from this ad')
        + ' because Google replaces the whole set rather than adding to it.'));
      var list = node('ul', 'copy-removed');
      removed.forEach(function (text) { list.append(node('li', null, text)); });
      box.append(list);
    } else {
      box.append(node('div', 'sn-note', 'Nothing is removed. Every asset the '
        + 'ad holds today is in the set you are submitting.'));
    }
    var was = (replaces.pinnedNow || []).length;
    var will = (replaces.pinnedAfter || []).length;
    if (was || will) {
      box.append(node('div', was && !will ? 'sn-guard' : 'sn-note',
        was + (was === 1 ? ' pin now, ' : ' pins now, ') + will + ' after. '
        + (was && !will ? 'Every pin on this ad is being dropped.'
           : 'Pins travel with the set you are submitting.')));
    }
    box.append(node('small', null, replaces.note || ''));
    return box;
  }

  function applyAdEdit() {
    var status = $('#copy-apply-status');
    var token = copyApproval;
    var epoch = copyEpoch;
    /* Round 1021 (Codex C1015-1): the ad the approval was reviewed on, so a
       retry is offered again only on that same ad, as it was read. */
    var reviewed = {state: adState, group: $('#copy-adgroup').value.trim(),
                    ad: $('#copy-ad').value.trim(), kind: format()};
    copyApproval = null;                 // single use, taken before it is sent
    if (!token) {
      status.textContent = 'Nothing is validated. Review the change first.';
      return;
    }
    $('#copy-apply').disabled = true;
    status.textContent = 'Applying…';
    post('/copy-apply', {approval: token}).then(function (out) {
      if (out && out.state === 'APPLIED' && out.mode === 'new') {
        status.textContent = 'Added a new paused ad beside the serving ad.';
        toast('The new paused ad carries this set of headlines and descriptions. The serving ad is unchanged.');
        loadAd();
      } else if (out && out.state === 'APPLIED') {
        status.textContent = 'Applied to the serving ad.';
        toast('The serving ad now carries this set of headlines and descriptions.');
        loadAd();
      } else {
        status.textContent = 'The account did not confirm this change. Check '
          + 'Google before retrying it.';
      }
    }).catch(function (e) {
      status.textContent = 'Not applied: ' + e.message;
      /* Round 1015 review: nothing was sent and the approval is still good
         (the ad group could not be read just before the send), so it is
         offered again rather than retired. */
      if (e.data && e.data.retry === true && !copyApproval && epoch === copyEpoch
          && reviewed.state && adState === reviewed.state && format() === reviewed.kind
          && $('#copy-adgroup').value.trim() === reviewed.group
          && $('#copy-ad').value.trim() === reviewed.ad) {
        copyApproval = token;
        var go = $('#copy-apply');
        if (go) { go.disabled = overLimit(); go.className = 'button primary'; }
      }
    });
  }

  /* The ids are not all needed at once. A responsive search ad is addressed by
     ad group and ad, an asset group by its own id, and landing page copy by
     neither. Showing all three every time invites someone to fill in the wrong
     one. */
  /* Each format addresses a different Google object, so each asks for a
     different thing. A search ad is picked from the account tree. An asset
     group still takes its id, because nothing lists those yet. Landing page
     copy needs neither. */
  function showInputs(kind) {
    var picker = $('#ad-picker');
    var tree = picker ? picker.querySelector('.picker-grid') : null;
    var head = picker ? picker.querySelector('.picker-head') : null;
    var batch = $('#pick-batch');
    var asset = $('#copy-assetgroup-row');
    if (tree) tree.hidden = kind !== 'rsa';
    if (head) head.hidden = kind !== 'rsa';
    if (batch) batch.hidden = kind !== 'rsa';
    if ($('#pick-status')) $('#pick-status').hidden = kind !== 'rsa';
    if (asset) asset.hidden = kind !== 'pmax';
    if (picker) picker.hidden = kind === 'landing';
    var capture = $('#copy-capture');
    if (capture) {
      capture.textContent = kind === 'rsa' ? 'Read the page'
        : 'Read the page at the URL below';
    }
    var lead = $('#copy-page-lead');
    if (lead) {
      lead.textContent = kind === 'rsa'
        ? 'September reads the page from the ad\u2019s own final URL, so there '
          + 'is nothing to paste. What it records is the URL it asked for, the '
          + 'URL it ended on, the status a visitor would have got, and a hash '
          + 'of what came back.'
        : 'Give the URL below and September will read the page itself. What it '
          + 'records is the URL it asked for, the URL it ended on, the status a '
          + 'visitor would have got, and a hash of what came back.';
    }
    var note = $('#copy-inputs-note');
    if (note) {
      note.textContent = kind === 'landing'
        ? 'Landing page copy is written from the page below, so no Google id '
          + 'is needed.' : '';
      note.hidden = kind !== 'landing';
    }
  }

  /* ------------------------------------------------- reading the ad itself */
  var adReadSequence = 0;
  function loadAd(then) {
    var group = $('#copy-adgroup').value.trim();
    var ad = $('#copy-ad').value.trim();
    if (!group || !ad) {
      copyStatus('Pick a campaign, an ad group and an ad above.');
      return;
    }
    var sequence = ++adReadSequence;
    copyApproval = null;
    copyEpoch += 1;                     // Round 1021 (Codex C1015-1): a new read retires the approval
    copyStatus('Reading everything this ad is carrying\u2026');
    post('/ad-assets', {adGroupId: group, adId: ad}).then(function (d) {
      if (sequence !== adReadSequence || $('#copy-adgroup').value.trim() !== group
          || $('#copy-ad').value.trim() !== ad || format() !== 'rsa') return;
      adState = d;
      copyEpoch += 1;                   // Round 1021 (Codex C1015-1): so does the state it read
      adState.headlines = d.headlines || [];
      adState.descriptions = d.descriptions || [];
      copyStatus('Read ' + adState.headlines.length + ' headlines and '
        + adState.descriptions.length + ' descriptions from '
        + (d.adGroup || 'this ad group') + '.');
      if(pendingMessageAssets){
        var proposal=pendingMessageAssets;pendingMessageAssets=null;
        if(proposal.adId===ad&&proposal.adGroupId===group){
          try{var merged=global.SeptemberAssetReview.merge(proposal.before,adState,proposal.changes);adState.headlines=merged.headlines;adState.descriptions=merged.descriptions;copyStatus(proposal.changes.length+' selected Message Match changes staged. All other assets and pins retained. Review and validate before publishing.');}
          catch(error){copyStatus(error.message+' No suggestions were applied.');}
        }
      }
      renderDrafts();
      if (then) then();
    }).catch(function (e) { if (sequence === adReadSequence) copyStatus(e.message); });
  }

  if ($('#copy-type')) $('#copy-type').onchange = function () {
    copyApproval = null;
    copyEpoch += 1;                     // Round 1021 (Codex C1015-1): another format retires it too
    renderDrafts();
  };

  if ($('#copy-generate')) $('#copy-generate').onclick = function () {
    var button = $('#copy-generate');
    if (!copyPageId) {
      copyStatus('Read the page first. A draft cannot be written without the '
        + 'page the ad sends people to.');
      return;
    }
    button.disabled = true;
    copyStatus('Reading the ad and the page, then drafting…');
    var payload = {pageId: copyPageId};
    if (format() === 'pmax') {
      payload.assetGroupId = $('#copy-assetgroup').value.trim();
    } else {
      payload.adGroupId = $('#copy-adgroup').value.trim();
      payload.adId = $('#copy-ad').value.trim();
    }
    post('/generate-copy', payload).then(function (d) {
      var result = (d.results || [])[0] || {};
      if (result.state !== 'complete') {
        copyDrafts = null;
        copyStatus(result.error || result.reason
          || 'No draft was produced. Nothing is shown rather than something '
             + 'invented.');
        renderDrafts();
        return;
      }
      copyDrafts = result.drafts || [];
      copyStatus('Drafted under business context version ' + d.context_version
        + '. ' + (result.finding || '') + ' ' + (result.claim_review || ''));
      if (format() === 'rsa' && !adState) { loadAd(); return; }
      renderDrafts();
    }).catch(function (e) {
      copyDrafts = null;
      copyStatus(e.message);
      renderDrafts();
    }).finally(function () { button.disabled = false; });
  };

  if ($('#export-copy')) $('#export-copy').onclick = function () {
    if (!copyDrafts) return;
    var blob = new Blob([JSON.stringify(copyDrafts, null, 2)],
                        {type: 'application/json'});
    var link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = 'september-copy-drafts.json';
    link.click();
    URL.revokeObjectURL(link.href);
  };

  /* Round 80 (Jefe): "why is the master analysis emty". Partly because these
     buttons were rendered and never wired, so a row that HAD been analysed
     still went nowhere when you clicked it. */
  $$('[data-open-draft]').forEach(function (button) {
    button.onclick = function () {
      var ident = button.dataset.openDraft || '';
      var kind = button.dataset.draftKind || 'rsa';
      copyApproval = null;
      copyEpoch += 1;                   // Round 1021 (Codex C1015-1): another ad or format
      var select = $('#copy-type');
      if (select) select.value = kind;
      var run = stored[ident];
      copyDrafts = run && run.result ? (run.result.drafts || []) : null;
      if (!run) {
        copyStatus('The stored reasoning for this row has not loaded, so no '
          + 'suggestions are shown. The ad itself is still read below.');
      }
      if (kind === 'pmax') {
        $('#copy-assetgroup').value = button.dataset.assetGroup || '';
        adState = null;
        renderDrafts();
      } else {
        $('#copy-adgroup').value = button.dataset.adGroup || '';
        $('#copy-ad').value = button.dataset.adId || '';
        adState = null;
        renderDrafts();
        if (kind === 'rsa' && $('#copy-adgroup').value && $('#copy-ad').value) {
          loadAd();
        }
      }
      var studio = $('#copy-studio');
      if (studio && studio.scrollIntoView) {
        studio.scrollIntoView({behavior: motion(), block: 'start'});
      }
    };
  });

  /* -------------------------------------- the landing page, taken apart */
  /* Round 82 (Jefe's CRO protocol). The inventory and the faults are counted
     from the page's own HTML by the server. The DNA, the element jobs and the
     three bottlenecks are the analysis reading that inventory. The panel keeps
     those two apart on screen, because one is a count and the other is a
     reading, and a person deciding what to change should know which is which. */
  function auditCounts(inv) {
    var box = node('div', 'audit-counts');
    [['H1s', (inv.h1 || []).length],
     ['Headings', (inv.headings || []).length],
     ['Images', (inv.images || []).length],
     ['No alt text', inv.images_without_alt],
     ['Calls to action', (inv.buttons || []).length + (inv.cta_links || []).length],
     ['Form fields', (inv.forms || []).reduce(function (n, f) {
       return n + (f.field_count || 0); }, 0)],
     ['Words', inv.word_count],
     ['First CTA', inv.first_cta_position === null
       ? 'none' : Math.round(inv.first_cta_position * 100) + '% down']
    ].forEach(function (pair) {
      var cell = node('div');
      cell.append(node('dt', null, pair[0]),
                  node('dd', null, String(pair[1])));
      box.append(cell);
    });
    return box;
  }

  function renderAudit(result) {
    var box = $('#audit-body');
    box.replaceChildren();
    var inv = result.inventory || {};
    var dna = result.dna || {};

    box.append(node('h3', null, 'Page DNA'));
    var grid = node('div', 'audit-dna');
    [['Value proposition', dna.value_proposition],
     ['Audience', dna.audience],
     ['Primary call to action', dna.core_cta],
     ['Offer', dna.offer],
     ['Objections it answers', (dna.objections || []).join('; ')]
    ].forEach(function (pair) {
      if (!pair[1]) return;
      var cell = node('div');
      cell.append(node('dt', null, pair[0]), node('dd', null, pair[1]));
      grid.append(cell);
    });
    box.append(grid);

    box.append(node('h3', null, 'Counted from the page'));
    box.append(auditCounts(inv));
    if ((inv.sections_missing || []).length) {
      box.append(node('div', 'sn-note', 'No section on this page is marked as: '
        + inv.sections_missing.join(', ')
        + '. That is read from ids and class names, so a page can have the '
        + 'section without naming it.'));
    }

    var faults = result.observedFaults || [];
    if (faults.length) {
      box.append(node('h3', null, 'Faults in the document itself'));
      var list = node('div', 'audit-faults');
      faults.forEach(function (fault) {
        var row = node('div', 'audit-fault ' + (fault.severity || 'low'));
        row.append(node('b', null, fault.severity || 'low'));
        var body = node('div');
        body.append(node('span', null, fault.fact));
        body.append(node('small', null, fault.why));
        row.append(body);
        list.append(row);
      });
      box.append(list);
    }

    if ((result.elements || []).length) {
      box.append(node('h3', null, 'What each element is doing'));
      var wrap = node('div', 'audit-table');
      var table = document.createElement('table');
      var head = document.createElement('thead');
      var hr = document.createElement('tr');
      ['Element', 'Where', 'The job it performs', 'Reading'].forEach(function (h) {
        hr.append(node('th', null, h));
      });
      head.append(hr);
      var tbody = document.createElement('tbody');
      result.elements.forEach(function (row) {
        var tr = document.createElement('tr');
        tr.append(node('td', null, row.element));
        tr.append(node('td', null, row.where));
        tr.append(node('td', null, row.job));
        var read = node('td', null, '');
        read.append(node('span', 'reading ' + row.reading, row.reading));
        tr.append(read);
        tbody.append(tr);
      });
      table.append(head, tbody);
      wrap.append(table);
      box.append(wrap);
    }

    box.append(node('h3', null, 'The three bottlenecks'));
    var friction = node('div', 'audit-friction');
    (result.friction || []).forEach(function (item, index) {
      var card = node('article');
      card.append(node('h4', null, (index + 1) + '. ' + item.title));
      if (item.what) card.append(node('p', null, item.what));
      if (item.why) card.append(node('p', null, item.why));
      if (item.fix) card.append(node('p', 'fix', 'What to change: ' + item.fix));
      friction.append(card);
    });
    box.append(friction);
    box.append(node('small', null, result.basis || ''));
  }

  if ($('#audit-run')) $('#audit-run').onclick = function () {
    var button = $('#audit-run');
    if (!capturedPage || capturedPage.html === false) {
      $('#audit-status').textContent = 'Read the page first. The audit works '
        + 'from the HTML, so it cannot run on pasted text.';
      return;
    }
    button.disabled = true;
    $('#audit-status').textContent = 'Reading the document, then the argument'
      + '\u2026';
    post('/audit-page', {pageId: copyPageId}).then(function (d) {
      var result = (d.results || [])[0] || {};
      if (result.state !== 'complete') {
        $('#audit-status').textContent = result.error || result.reason
          || 'The audit did not complete. Nothing is shown rather than half of '
             + 'one.';
        $('#audit-body').replaceChildren();
        return;
      }
      $('#audit-status').textContent = 'Audited '
        + (capturedPage.final_url || '') + ' as read at '
        + (capturedPage.fetched_at || '').slice(0, 19).replace('T', ' ')
        + ', under business context version ' + d.context_version + '.';
      renderAudit(result);
    }).catch(function (e) {
      $('#audit-status').textContent = e.message;
    }).finally(function () { button.disabled = false; });
  };

  /* Round 82: the Landing Page & Quality tab was rendered and never wired, so
     clicking it did nothing and the panel behind it had never been seen. Same
     defect as the master table buttons in round 80, found the same way: by
     trying to use it. */
  /* Round 85 (Jefe): "the thing for the landing page and quality are not
     correct". The forensic audit sat in this pane behind a button that only
     the copy workspace could enable, and the copy workspace is in the other
     pane, so from here the audit could never run and its own status line told
     you to go somewhere you could not see. The picker and the page reader are
     single elements that move to whichever pane is open. One selection, one
     captured page, no second copy of the state to drift out of step. */
  var movable = [];
  ['#ad-picker', '.copy-page'].forEach(function (sel) {
    var node = root.querySelector(sel);
    if (node && node.parentNode) {
      movable.push({node: node, home: node.parentNode, after: node.nextSibling});
    }
  });

  function relocate(wanted) {
    var host = $('#audit-picker-host');
    movable.forEach(function (held) {
      if (wanted === 'quality') {
        if (host && held.node.parentNode !== host) host.append(held.node);
      } else if (held.node.parentNode !== held.home) {
        held.home.insertBefore(held.node, held.after);
      }
    });
  }

  $$('[data-match-view]').forEach(function (tab) {
    tab.onclick = function () {
      var wanted = tab.dataset.matchView;
      $$('[data-match-view]').forEach(function (other) {
        other.classList.toggle('selected', other === tab);
        other.setAttribute('aria-selected', String(other === tab));
      });
      var analysis = $('#match-analysis'), quality = $('#match-quality');
      if (analysis) analysis.hidden = wanted !== 'analysis';
      if (quality) quality.hidden = wanted !== 'quality';
      relocate(wanted);
    };
  });

  if ($('#quality-copy')) $('#quality-copy').onclick = function () {
    var tab = root.querySelector('[data-match-view="analysis"]');
    if (tab) tab.click();
    var select = $('#copy-type');
    if (select) {
      select.value = 'landing';
      if (select.onchange) select.onchange();
    }
    var studio = $('#copy-studio');
    if (studio && studio.scrollIntoView) {
      studio.scrollIntoView({behavior: motion(), block: 'start'});
    }
  };

  /* Round 83 (Jefe): the Inspect buttons on Reach & Competition were rendered
     and styled in round 78 and never wired, so clicking one did nothing. Found
     by sweeping every control on the page for a listener.

     What it opens is only what the page already read: the two figures, the move
     between them, and what Google said when it withheld one. A lost impression
     share metric has no breakdown behind it that September has read, so this
     does not pretend to have one. */
  /* Round 664: the reach card arrives in its own frame (opt-reach) after the
     interface has booted, so its buttons are heard through one listener on
     the interface rather than bound once at boot. */
  root.addEventListener('click', function (event) {
    var button = event.target && event.target.closest ? event.target.closest('[data-inspect]') : null;
    if (!button || !root.contains(button)) return;
    (function () {
      var d = button.dataset;
      var now = parseFloat(d.inspectNow), was = parseFloat(d.inspectWas);
      drawer(String(d.inspectLabel || 'Reach').toUpperCase(), function (body) {
        body.append(node('h2', null, d.inspectLabel || 'Reach'));
        var grid = node('div', 'sn-grid');
        [['Now', isFinite(now) ? (now * 100).toFixed(0) + '%' : 'unavailable'],
         ['Previously', isFinite(was) ? (was * 100).toFixed(0) + '%' : 'unavailable'],
         ['Move', isFinite(now) && isFinite(was)
           ? ((now - was) * 100).toFixed(1) + ' pp' : 'unavailable']
        ].forEach(function (pair) {
          var cell = node('div');
          cell.append(node('dt', null, pair[0]), node('dd', null, pair[1]));
          grid.append(cell);
        });
        body.append(grid);
        if (d.inspectWhy) {
          body.append(node('p', 'sn-unknown', d.inspectWhy));
        }
        body.append(node('p', null, 'Google censors impression share at both '
          + 'ends, reporting a marker rather than a number below ten percent '
          + 'and above ninety. A censored figure is shown as censored and is '
          + 'never plotted as 9.99 percent.'));
        body.append(node('p', null, 'This is the campaign scope figure the '
          + 'page already read. September has not read a breakdown behind it, '
          + 'so none is shown here rather than one being assembled.'));
      });
    }());
  });

  /* Keyword and query evidence share IDs; totals never come from summing the query report. */
  var keywordBundle = JSON.parse(($('#keyword-evidence') || {}).textContent || '{}');
  var keywordRows = keywordBundle.keywords || [], chosenKeywords = new Set(), keywordBusy = false;
  var keywordMap = new Map(keywordRows.map(function(k){return [k.keywordRef,k];}));
  keywordRows.forEach(function(k){if ($('#term-keyword')) $('#term-keyword').add(new Option(k.keyword+' · '+k.ad_group,k.keywordRef));});
  fillScope($('#keyword-campaign'),new Map(keywordRows.map(function(k){return [k.campaignId,k.campaign];})),'All campaigns');
  function keywordFilters() {
    var q = ($('#keyword-search') || {}).value || '', c = ($('#keyword-campaign') || {}).value || '', g = ($('#keyword-group') || {}).value || '';
    $$('#keyword-rows tr').forEach(function(tr){tr.hidden = !(tr.dataset.keyword.includes(q.toLowerCase()) && (!c || tr.dataset.kwCampaign === c) && (!g || tr.dataset.kwGroup === g));});
    var hidden = $$('[data-keyword-select]').filter(function(b){return b.checked && b.closest('tr').hidden;}).length;
    if ($('#keyword-status')) $('#keyword-status').textContent = chosenKeywords.size+' selected'+(hidden ? ' · '+hidden+' hidden; analysis includes them' : '')+' · Maximum 20 per run.';
    if ($('#keyword-run')) $('#keyword-run').disabled = keywordBusy || !chosenKeywords.size || chosenKeywords.size > 20;
    updateSummary('keywords',$$('#keyword-rows tr'));
  }
  if ($('#keyword-search')) $('#keyword-search').oninput = keywordFilters;
  function keywordGroups(){
    var c=($('#keyword-campaign') || {}).value || '';
    fillScope($('#keyword-group'),new Map(keywordRows.filter(function(k){return !c || k.campaignId===c;}).map(function(k){return [k.adGroupId,k.ad_group];})),'All ad groups');
  }
  if ($('#keyword-campaign')) $('#keyword-campaign').onchange = function(){keywordGroups();keywordFilters();};
  if ($('#keyword-group')) $('#keyword-group').onchange = keywordFilters;
  keywordGroups();keywordFilters();
  $$('[data-keyword-select]').forEach(function(b){b.onchange=function(){if(b.checked) chosenKeywords.add(b.dataset.keywordSelect);else chosenKeywords.delete(b.dataset.keywordSelect);keywordFilters();};});
  if ($('#keyword-run')) $('#keyword-run').onclick = function(){
    if (keywordBusy || !chosenKeywords.size || chosenKeywords.size>20) return;
    keywordBusy=true;keywordFilters();$('#keyword-status').textContent='Reading linked queries, competitive evidence and business context…';
    post('/analyze-keywords',{rows:Array.from(chosenKeywords).map(function(ref){var k=keywordMap.get(ref);return {adGroupId:k.adGroupId,keywordId:k.id};})})
      .then(function(){loadStored();$('#keyword-status').textContent='Analysis saved. Review the reasoning before making changes.';})
      .catch(function(e){$('#keyword-status').textContent=e.message;})
      .finally(function(){keywordBusy=false;$('#keyword-run').disabled=!chosenKeywords.size || chosenKeywords.size>20;});
  };
  function showKeywordQueries(k) {
    $('#drawer').close();showTool('terms');
    $('#term-campaign').value='';scopeGroups();$('#term-group').value='';
    $('#term-search').value='';filter='all';$('#term-keyword').value=k.keywordRef;applyFilter();
    $$('[data-term-filter]').forEach(function(b){b.classList.toggle('selected',b.dataset.termFilter==='all');});
  }
  function drawKeyword(k, source, competition) {
    drawer('KEYWORD DECISION',function(body){
      body.append(node('h2',null,k.keyword),node('p','cite',k.campaign+' / '+k.ad_group+' · '+k.matchType));
      body.append(node('p','cite',(source.start||'')+' to '+(source.end||'')+' · '+(source.timezone||'Displayed window')));
      var d=k.decision||{}, summary=node('div','keyword-summary');
      [['Keyword spend',money(k.cost)],['Conversions',num(k.conversions)],['Current CPA',money(d.cpa)],['Conversion value',money(k.conversionValue)]].forEach(function(pair){var card=node('div');card.append(node('small',null,pair[0]),node('strong',null,pair[1]));summary.append(card);});
      body.append(summary,node('h3',null,d.recommendation),node('p',null,d.why));
      var action=node('button','button','Review these queries'); action.onclick=function(){showKeywordQueries(k);};body.append(action);
      body.append(node('h3',null,'Separate the keyword from its query mix'));
      var list=node('div','keyword-scenarios'), scenario=node('div','keyword-scenario-result');
      var toggles=[];
      (k.terms||[]).forEach(function(t){var line=node('label','keyword-query-row'), b=node('input');b.type='checkbox';b.checked=t.conversions===0&&t.cost>0;b.disabled=t.conversions!==0;
        b.setAttribute('aria-label','Model excluding '+t.term);b.onchange=calculate; toggles.push({box:b,row:t});
        var text=node('span');text.append(node('strong',null,t.term),node('small',null,money(t.cost)+' spend · '+num(t.conversions)+' conversions'));
        line.append(b,text);list.append(line);});
      function calculate(){
        var selected=toggles.filter(function(t){return t.box.checked;}), cost=0n, valid=true;
        selected.forEach(function(t){var raw=t.row.costMicros;if(!/^\d+$/.test(String(raw ?? '')))valid=false;else cost+=BigInt(raw);});
        var parent=d.keywordCostMicros, conv=d.conversionsDecimal;
        scenario.replaceChildren(node('small',null,'HISTORICAL REMAINDER SCENARIO'));
        if(valid && d.coverage==='reported_queries_only' && /^\d+$/.test(String(parent??'')) && /^\d+(?:\.\d+)?$/.test(String(conv??'')) && BigInt(parent)>=cost){
          var parts=conv.split('.'), scale=10n**BigInt((parts[1]||'').length), units=BigInt(parts.join(''));
          if(units>0n){
            // CPA cents = remainder micros * conversion scale / (10,000 * conversion units).
            var numerator=(BigInt(parent)-cost)*scale, denominator=10000n*units;
            var cents=(2n*numerator+denominator)/(2n*denominator);
            scenario.append(node('strong',null,summaryMoney(cents*10000n)+' CPA'),node('p',null,'('+summaryMoney(BigInt(parent))+' − '+summaryMoney(cost)+') ÷ '+conv+' recorded conversions.'));
          }else valid=false;
        }else valid=false;
        if(!valid)scenario.append(node('strong',null,'Scenario unavailable'),node('p',null,'Complete, deduplicated, reconciled query evidence and positive recorded conversions are required.'));
        scenario.append(node('small',null,d.scenarioNote||'Historical arithmetic, not a forecast.'));
      }
      body.append(list,scenario);calculate();
      body.append(node('p','cite',(d.unreportedQuerySpend == null ? 'Unreported-query remainder unavailable because this read is incomplete or inconsistent.' : 'Spend outside the reconciled reported queries: '+money(d.unreportedQuerySpend)+'.')+' Do not assume missing queries have no value. Conversion lag and tracking need review.'));
      if(stored['keyword:'+k.keywordRef]) body.append(structuredWhy(stored['keyword:'+k.keywordRef]));
      var competitive=node('div','keyword-competition');body.append(competitive);
      function pair(label,value,why,percent){
        competitive.append(node('h4',null,label));
        function format(v){return typeof v==='number'&&isFinite(v)?(percent?(v*100).toFixed(1)+'%':num(v)):'Not reported';}
        var line=value?format(value.previous)+' → '+format(value.current):'Not reported for both windows';
        if(!value&&why&&typeof why==='object') line += ' · previous '+(why.previous||'unknown')+' / current '+(why.current||'unknown');
        else if(!value&&typeof why==='string') line += ' · '+why;
        competitive.append(node('p','metric-move',line));
      }
      if(competition){
        competitive.append(node('h3',null,'Competition and quality · same keyword'));
        if(competition.state==='unavailable') competitive.append(node('p','sn-unknown',competition.error||competition.reason||'Competitive metrics could not be read.'));
        pair('Search impression share',competition.share,competition.shareUnavailable,true);
        pair('Lost impression share · rank',competition.rank,competition.rankUnavailable,true);
        competitive.append(node('p','cite',competition.budgetScope||'Budget is a campaign setting; no keyword budget cause is asserted.'));
        competitive.append(node('h4',null,'Quality Score and component history'));
        competitive.append(node('p',null,'Current Quality Score: '+num((competition.quality||{}).current)));
        var history=competition.qualityHistory||{}, historyBox=node('details'),historyHead=node('summary',null,(history.points||[]).length+' recorded days · open history');historyBox.append(historyHead);
        if(history.state==='complete'){var historyTable=node('table'),header=node('tr');['Date','Score','Ad relevance','Page','Expected CTR'].forEach(function(h){header.append(node('th',null,h));});historyTable.append(header);
          (history.points||[]).forEach(function(p){var tr=node('tr');['date','overall','adRelevance','landingPage','expectedCtr'].forEach(function(key){tr.append(node('td',null,p[key]==null?'Not reported':String(p[key]).replaceAll('_',' ').toLowerCase()));});historyTable.append(tr);});historyBox.append(historyTable);
        }else historyBox.append(node('p',null,history.error||history.reason||'History was not returned.'));
        competitive.append(historyBox);
        pair('Previous → current CPA',{previous:competition.previousCPA,current:competition.currentCPA});
        pair('Previous → current conversions',{previous:competition.previousConversions,current:competition.currentConversions});
        competitive.append(node('p',null,'These are observations, not proof that competitors increased spend. Quality Score is a diagnostic, not the auction formula.'));
        var auction=competition.auctionInsights||{};
        competitive.append(node('h3',null,'Auction Insights'),node('p','cite',auction.origin||auction.message||'Not imported'));
        if(auction.rows){var table=node('table','keyword-auctions'),head=node('tr');['Domain / period','IS','Overlap','Above you','Top','Abs. top','Outranking'].forEach(function(x){head.append(node('th',null,x));});table.append(head);
          auction.rows.forEach(function(r){var tr=node('tr');tr.append(node('td',null,r.domain+' / '+r.period));['impression_share','overlap_rate','position_above_rate','top_of_page_rate','absolute_top_of_page_rate','outranking_share'].forEach(function(f){var v=r[f];tr.append(node('td',null,v?(v.bound==='lt'?'<':v.bound==='gt'?'>':'')+(v.value*100).toFixed(1)+'%':'--'));});table.append(tr);});var scroll=node('div','keyword-auction-scroll');scroll.append(table);competitive.append(scroll);}
        var details=node('details'),sum=node('summary',null,'Import a scoped Auction Insights export');details.append(sum);
        details.append(node('p',null,'Use the normalized CSV template below. Export this keyword’s Auction Insights for '+source.start+' to '+source.end+' (current), and the immediately preceding period of equal length (previous). This import records your scope confirmation; it cannot independently verify the export.'));
        var template=node('button','button','Download CSV template');template.onclick=function(){var csv='domain,period,impression_share,overlap_rate,position_above_rate,top_of_page_rate,absolute_top_of_page_rate,outranking_share\n';var a=node('a');a.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}));a.download='auction-insights-template.csv';a.click();setTimeout(function(){URL.revokeObjectURL(a.href);},0);};details.append(template);
        var file=node('input');file.type='file';file.accept='.csv,text/csv';file.setAttribute('aria-label','Auction Insights CSV');
        var confirm=node('input');confirm.type='checkbox';var label=node('label');label.append(confirm,document.createTextNode('This export is for this keyword and these two windows.'));
        var save=node('button','button','Import evidence'),message=node('p');save.onclick=function(){if(!confirm.checked||!file.files[0]){message.textContent='Choose the CSV and confirm its scope first.';return;}save.disabled=true;
          file.files[0].text().then(function(csv){return post('/auction-import',{keywordId:k.id,adGroupId:k.adGroupId,source:source,scopeConfirmed:true,csv:csv});})
            .then(function(record){competition.auctionInsights=record;drawKeyword(k,source,competition);}).catch(function(e){message.textContent=e.message;save.disabled=false;});};details.append(file,label,save,message);competitive.append(details);
      }else competitive.append(node('p','cite','Competitive evidence is read on request.'));
      var refresh=node('button','button primary','Read current competition and quality');refresh.onclick=function(){refresh.disabled=true;refresh.textContent='Reading evidence…';
        post('/keyword-inspect',{keywordId:k.id,adGroupId:k.adGroupId}).then(function(result){drawKeyword(result.keyword,result.source,result.competition);})
          .catch(function(e){refresh.disabled=false;refresh.textContent='Retry evidence read';competitive.append(node('p','sn-unknown',e.message));});};body.append(refresh);
    });
  }
  document.addEventListener('message-match:keyword',function(event){
    if(!root.isConnected)return;
    var value=event.detail||{};
    toast('Reading keyword history and competitive evidence…');
    post('/keyword-inspect',{keywordId:value.keywordId,adGroupId:value.adGroupId})
      .then(function(result){drawKeyword(result.keyword,result.source,result.competition);})
      .catch(function(error){toast(error.message);});
  });
  $$('.keyword-link').forEach(function(b){b.onclick=function(){var k=keywordMap.get(b.dataset.keywordRef);if(k) drawKeyword(k,keywordBundle.source||{},null);else toast('Keyword totals were not returned. No matching keyword is guessed.');};});
  if(['terms','keywords'].includes(location.hash.slice(1))) showTool(location.hash.slice(1));

  renderDrafts();

  refreshSelectionBar();
  applyFilter();
  }
  /* Round 1036 (circles audit Dec 5, rank 9): one script asked for on demand,
     with this script's own ?v= (the round 913 lookup in loadPanelScripts), so
     the server keeps it a year like every other versioned asset. ready() says
     whether it already ran; done(ok) is told once per call. Calls made while it
     loads wait for the same request, and one that fails is taken out so the
     next call asks again. The record lives on window, as round 897's does,
     because Turbo can run this file again on a later visit. */
  function loadOnDemand(src, ready, done) {
    if (ready()) { done(true); return; }
    var jobs = global.__optOnDemand || (global.__optOnDemand = {});
    if (jobs[src]) { jobs[src].push(done); return; }
    var waiting = jobs[src] = [done];
    var me = document.querySelector('script[src*="/static/optimization-v7.js"]');
    var ver = (me && (me.getAttribute('src').match(/[?&]v=([^&#]+)/) || [])[1]) || '';
    var s = document.createElement('script');
    s.src = ver ? src + '?v=' + encodeURIComponent(ver) : src;
    function finish(loaded) {
      delete jobs[src];
      if (!loaded && s.parentNode) s.parentNode.removeChild(s);
      var ok = loaded && ready();
      for (var i = 0; i < waiting.length; i++) waiting[i](ok);
    }
    s.onload = function () { finish(true); };
    s.onerror = function () { finish(false); };
    document.head.appendChild(s);
  }
  /* Round 897 (circles audit Nov 21, speed rule 4: lazy load below the fold).
     The Message Match panel sits low in the opt-main frame, so its two scripts
     are asked for only when the panel comes within 600px of the screen, or at
     once when the address opens it (#message-lab, #assets) or the browser has
     no IntersectionObserver. They load once per page life, delivery.js first
     (message-match.js sends it events), and each boots itself when it runs.
     Review N897-1: a script that fails to load is asked for again on the next
     visit; one that ran is never asked for twice. */
  var LAZY_PANEL_SCRIPTS = ['/static/delivery.js', '/static/message-match.js'];
  function loadPanelScripts() {
    if (global.__optPanelScripts) return;
    global.__optPanelScripts = true;
    var ran = global.__optPanelRan || (global.__optPanelRan = {});
    /* Round 913 (speed): ask with this script's own ?v=, so the server keeps
       them a year like every other versioned asset. */
    var me = document.querySelector('script[src*="/static/optimization-v7.js"]');
    var ver = (me && (me.getAttribute('src').match(/[?&]v=([^&#]+)/) || [])[1]) || '';
    LAZY_PANEL_SCRIPTS.forEach(function (src) {
      if (ran[src]) return;
      var s = document.createElement('script');
      s.src = ver ? src + '?v=' + encodeURIComponent(ver) : src;
      s.async = false;   /* run in list order */
      s.onload = function () { ran[src] = true; };
      s.onerror = function () { global.__optPanelScripts = false; };
      document.head.appendChild(s);
    });
  }
  function lazyPanels() {
    if (global.__optPanelScripts) return;
    var lab = document.getElementById('message-lab');
    if (!lab) return;
    if (global.__optPanelWatch) { global.__optPanelWatch.disconnect(); global.__optPanelWatch = null; }
    var hash = location.hash.slice(1);
    if (hash === 'message-lab' || hash === 'assets' || !('IntersectionObserver' in global)) {
      loadPanelScripts();
      return;
    }
    var watch = new IntersectionObserver(function (entries) {
      for (var i = 0; i < entries.length; i++) {
        if (entries[i].isIntersecting) {
          watch.disconnect();
          global.__optPanelWatch = null;
          loadPanelScripts();
          return;
        }
      }
    }, {rootMargin: '600px 0px'});
    global.__optPanelWatch = watch;
    watch.observe(lab);
  }
  boot();
  lazyPanels();
  document.addEventListener('turbo:load', lazyPanels);
  document.addEventListener('turbo:frame-load', function (event) {
    if (!event.target || event.target.id !== 'opt-main') return;
    boot();
    lazyPanels();
    // The browser looked for the link's anchor before the frame arrived.
    // Round 898: an instant scroll. base.css makes html scroll smoothly, and a
    // smooth scroll here stopped near the top while the frame settled, so a
    // link to #message-lab left the panel far below the screen.
    var id = decodeURIComponent(location.hash.slice(1) || '');
    var spot = id && document.getElementById(id);
    if (spot && event.target.contains(spot)) {
      try { spot.scrollIntoView({block: 'start', behavior: 'instant'}); } catch (e) { spot.scrollIntoView(true); }
    }
  });
}(window));
