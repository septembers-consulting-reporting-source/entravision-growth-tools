/* The negative keyword editor, shared by Manage and Optimization.

   Round 77 (Jefe: "so it can go live now"). Codex asked for exactly this
   seam: "mountTermSelection is the explicit integration hook ... pass selected
   results to SeptemberNegativeActions.open(editorRoot, selectedRows, {slug,
   csrf})". They were right that there should be ONE editor. Two copies of a
   surface that writes to a live account is two places for a guard to be
   missing from.

   So this is the round 76 editor, lifted out of the Optimization page whole,
   with everything that made it safe:

     a generation, so a response from a superseded edit is discarded rather
     than validated into the current state;
     locked inputs and locked selection while a review or an apply is running;
     the submitted plan snapshotted, so what is checked is what was sent;
     approval tokens consumed before the request goes out, so a second click
     cannot resend a single use approval;
     an explicit APPLIED receipt rather than an HTTP 200 read as an outcome;
     the impact rendered as a panel with its own figures;
     a converting query and a phrase the business called valuable both said
     out loud before the change is prepared.

   The host page supplies the rows and a lock callback. It supplies nothing
   else, and it cannot turn a guard off.

   Round 132 (L36): each row carries the follow up it came from (its origin:
   the search term in its ad group, or what the host page passes), and the
   prepare request sends it, so the change applied through the Manage
   approval returns to that follow up. The server checks the pointer and
   says when a destination cannot touch the query. The impact panel shows the
   last measured negative in the same destination, observed before and
   after, never proven lift.

   Round 142 (Codex, part 4): each review is a batch with its own id. The
   server prepares a change only after a recent, uncapped impact read of it
   (an unread impact stops that change here too), records each item's own
   state (prepared, applied, failed, unknown), refuses to apply one twice,
   and an unknown result offers a read back from the account before any
   retry. The batch is an index, not a transaction: each item keeps its own
   approval and write. */
(function (global) {
  'use strict';

  function node(tag, cls, txt) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt !== undefined && txt !== null) n.textContent = txt;
    return n;
  }
  function money(v) {
    return typeof v === 'number' && isFinite(v)
      ? v.toLocaleString(undefined, {minimumFractionDigits: 2,
                                     maximumFractionDigits: 2})
      : 'unknown';
  }
  function num(v) {
    return typeof v === 'number' && isFinite(v)
      ? v.toLocaleString(undefined, {maximumFractionDigits: 2}) : 'unknown';
  }

  /* The follow up a row came from: what the host passes, else the search
     term in its ad group (the key the Brain's search term follow up uses). */
  function newBatchId() {
    var bytes = new Uint8Array(16);
    (global.crypto || {}).getRandomValues
      ? global.crypto.getRandomValues(bytes)
      : bytes.forEach(function (_b, i) { bytes[i] = Math.floor(Math.random() * 256); });
    return Array.prototype.map.call(bytes, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
  }

  function originOf(r) {
    if (r.origin && typeof r.origin === 'object' && r.origin.kind && r.origin.key) {
      return {kind: String(r.origin.kind), key: String(r.origin.key).slice(0, 200)};
    }
    if (r.adGroupId && /^[0-9]{1,20}$/.test(String(r.adGroupId)) && r.term) {
      return {kind: 'search_term', key: (String(r.adGroupId) + ':' + String(r.term)).slice(0, 200)};
    }
    return null;
  }

  function Editor(root, rows, ctx) {
    this.root = root;
    this.ctx = ctx || {};
    this.base = '/c/' + encodeURIComponent(this.ctx.slug || '') + '/optimize';
    this.generation = 1;
    this.busy = false;
    this.destinations = null;
    this.ready = [];
    this.rows = (rows || []).map(function (r) {
      return {source: r.source || r.term, term: r.term,
              adGroupId: r.adGroupId || '', campaignId: r.campaignId || '',
              conversions: (r.conversions === undefined || r.conversions === null
                            || r.conversions === '')
                ? null : Number(r.conversions),
              verdict: r.verdict || '',
              text: r.text || r.term,
              matchType: r.matchType || 'EXACT', on: true,
              origin: originOf(r)};
    });
    this.selectedDestinations = [];
  }

  Editor.prototype.post = function (path, payload) {
    return fetch(this.base + path, {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json',
                'X-CSRF-Token': this.ctx.csrf || ''},
      body: JSON.stringify(payload)
    }).then(function (r) {
      return r.json().catch(function () {
        throw Error('The request did not complete.');
      }).then(function (d) {
        /* Round 148: the answer travels with the error, so a refusal and
           an unconfirmed change are told apart by their state, not by
           matching words. */
        if (!r.ok) {
          var e = Error(d.error || d.message || 'The request did not complete.');
          e.data = d;
          throw e;
        }
        return d;
      });
    });
  };

  Editor.prototype.$ = function (id) { return this.root.querySelector('#' + id); };

  Editor.prototype.bump = function () {
    this.generation += 1;
    return this.generation;
  };

  Editor.prototype.lock = function (on) {
    this.busy = on;
    this.root.querySelectorAll('input, select, button').forEach(function (el) {
      if (el.id === 'neg-review' || el.id === 'neg-apply') return;
      el.disabled = on;
    });
    if (typeof this.ctx.onLock === 'function') this.ctx.onLock(on);
  };

  Editor.prototype.invalidate = function () {
    this.bump();
    this.ready = [];
    var results = this.$('neg-results');
    if (results) results.replaceChildren();
    var apply = this.$('neg-apply');
    if (apply) apply.disabled = true;
    var status = this.$('neg-status');
    if (status) {
      status.textContent = 'Edited since the last check. Review again before '
        + 'applying; each approval is single use and belongs to what was '
        + 'checked.';
    }
  };

  Editor.prototype.close = function () {
    if (this.busy) return false;
    this.bump();
    this.root.replaceChildren();
    if (typeof this.ctx.onClose === 'function') this.ctx.onClose();
    return true;
  };

  /* The two guards. Neither refuses: a person may know something the account
     does not, and this flow ends in a human approval either way. Both are
     said before the change is prepared rather than discovered after. */
  Editor.prototype.guards = function (row) {
    var out = [];
    if (row.conversions === null || !isFinite(row.conversions)) {
      // Round 77: Manage only returns the columns a person chose to show. If
      // conversions is not one of them, whether this query converted was not
      // checked, and that is not the same as it not having converted.
      out.push('Conversions are not among the columns this view returned, so '
        + 'whether this query converted was not checked. Add the conversions '
        + 'column, or read the impact below before approving.');
    } else if (row.conversions > 0) {
      out.push('This query converted ' + num(row.conversions)
        + (row.conversions === 1 ? ' time' : ' times')
        + ' in this window. A negative would stop it.');
    }
    if (row.verdict === 'Keep') {
      out.push('The recorded rule puts this query under Keep.');
    }
    if (!row.adGroupId) {
      out.push('This row carries no ad group, so an ad group destination '
        + 'cannot be checked against where it actually ran.');
    }
    return out;
  };

  Editor.prototype.loadDestinations = function () {
    var self = this;
    if (this.destinations) return Promise.resolve(this.destinations);
    return fetch(this.base + '/negative-destinations',
                 {credentials: 'same-origin'})
      /* Round 924: an answer that is not JSON reads as a plain reason, never the browser's parse error. */
      .then(function (r) { return r.json().catch(function () { throw Error('the answer came back in a form this page cannot use'); }); })
      .then(function (d) {
        if (!d || typeof d !== 'object') throw Error('the answer came back in a form this page cannot use');
        if (d.error) throw Error(d.error);
        self.destinations = d.items || [];
        return self.destinations;
      });
  };

  Editor.prototype.open = function () {
    var self = this, mine = this.bump();
    this.root.replaceChildren(this.build());
    try {
      this.root.scrollIntoView({behavior: (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'), block: 'nearest'});
    } catch (e) { /* older engines */ }
    this.loadDestinations().then(function () {
      if (self.generation !== mine) return;
      self.root.replaceChildren(self.build());
    }).catch(function (e) {
      if (self.generation !== mine) return;
      var warn = self.$('neg-dest-status');
      if (warn) {
        warn.textContent = 'The account’s lists, campaigns and ad groups '
          + 'could not be read: ' + e.message + '. Nothing can be applied '
          + 'until they are.';
      }
    });
    return this;
  };

  Editor.prototype.build = function () {
    var self = this;
    var wrap = node('div', 'sn-editor');
    var head = node('div', 'sn-editor-head');
    head.append(node('span', 'eyebrow', 'Selected search terms'));
    var close = node('button', null, '×');
    close.setAttribute('aria-label', 'Close the negative keyword editor');
    close.onclick = function () { self.close(); };
    head.append(close);
    wrap.append(head, node('h2', null, 'Add as negative keywords'),
      node('p', null, 'Choose the wording, match type and where it applies. '
        + 'Nothing is sent to Google until you approve it.'));

    wrap.append(node('h3', null, 'Negative keywords'));
    this.rows.forEach(function (row, i) {
      var line = node('div', 'sn-row');
      var on = document.createElement('input');
      on.type = 'checkbox'; on.checked = row.on; on.className = 'sn-check';
      on.setAttribute('aria-label', 'Include ' + row.term);
      on.onchange = function () { row.on = on.checked; self.invalidate(); };
      var text = document.createElement('input');
      text.type = 'text'; text.value = row.text;
      text.setAttribute('aria-label', 'Negative keyword text');
      text.oninput = function () { row.text = text.value; self.invalidate(); };
      var kind = document.createElement('select');
      kind.setAttribute('aria-label', 'Match type');
      ['EXACT', 'PHRASE', 'BROAD'].forEach(function (k) {
        var o = document.createElement('option');
        o.value = k; o.textContent = k;
        if (k === row.matchType) o.selected = true;
        kind.append(o);
      });
      kind.onchange = function () {
        row.matchType = kind.value;
        self.invalidate();
        self.root.replaceChildren(self.build());
      };
      line.append(on, text, kind);
      wrap.append(line);
      self.guards(row).forEach(function (warning) {
        wrap.append(node('div', 'sn-guard', warning));
      });
      if (row.matchType === 'BROAD') {
        wrap.append(node('div', 'sn-guard', 'Broad blocks these words in any '
          + 'order, so its effect cannot be read from this query alone. Read '
          + 'the impact below before approving.'));
      }
      if (i === self.rows.length - 1) {
        wrap.append(node('small', null, 'Exact blocks only the whole query. '
          + 'Phrase blocks the words in order. Broad blocks them in any order. '
          + 'Editing anything clears the previous check.'));
      }
    });

    wrap.append(node('h3', null, 'Apply to'));
    var status = node('p', null, this.destinations ? ''
      : 'Reading the account’s lists, campaigns and ad groups…');
    status.id = 'neg-dest-status';
    wrap.append(status);
    (this.destinations || []).forEach(function (dest) {
      var label = node('label', 'sn-dest');
      var box = document.createElement('input');
      box.type = 'checkbox'; box.className = 'sn-check';
      box.checked = self.selectedDestinations.some(function (d) {
        return d.type === dest.type && d.id === dest.id;
      });
      box.onchange = function () {
        if (box.checked) self.selectedDestinations.push(dest);
        else self.selectedDestinations = self.selectedDestinations
          .filter(function (d) {
            return !(d.type === dest.type && d.id === dest.id);
          });
        self.invalidate();
      };
      label.append(box, node('span', null, dest.name + ' · ' + dest.type
        + (dest.campaign ? ' · ' + dest.campaign : '')));
      wrap.append(label);
    });
    if (this.destinations) {
      wrap.append(node('small', null, 'A list affects every campaign attached '
        + 'to it, including ones attached later. There is no account wide '
        + 'destination here.'));
    }

    wrap.append(node('h3', null, 'Review changes'));
    var review = node('button', 'button primary sw-btn sw-primary',
                      'Review and validate selected changes');
    review.id = 'neg-review';
    review.onclick = function () { self.review(); };
    var apply = node('button', 'button sw-btn',
                     'Approve and apply validated changes');
    apply.id = 'neg-apply'; apply.disabled = true;
    apply.onclick = function () { self.apply(); };
    wrap.append(review, apply);
    var line = node('p', 'sn-status',
                    'Select terms and destinations, then review.');
    line.id = 'neg-status';
    var results = node('div', 'sn-results');
    results.id = 'neg-results';
    wrap.append(line, results);
    return wrap;
  };

  Editor.prototype.impactPanel = function (impact) {
    var box = node('div', 'sn-impact');
    if (impact.state !== 'estimated') {
      box.append(node('div', 'sn-unknown', 'The impact could not be estimated: '
        + (impact.reason || 'unavailable')
        + '. That is not the same as no impact.'));
      return box;
    }
    box.append(node('h4', null, 'What this would have blocked'));
    var grid = node('div', 'sn-grid');
    [['Terms', num(impact.terms)], ['Their spend', money(impact.cost)],
     ['Their clicks', num(impact.clicks)],
     ['Their conversions', num(impact.conversions)]].forEach(function (pair) {
      var cell = node('div');
      cell.append(node('dt', null, pair[0]), node('dd', null, pair[1]));
      grid.append(cell);
    });
    box.append(grid);
    if (typeof impact.conversions === 'number' && impact.conversions > 0) {
      box.append(node('div', 'sn-guard', 'Those queries converted '
        + num(impact.conversions)
        + (impact.conversions === 1 ? ' time' : ' times')
        + ' in the window. This negative would have blocked them too.'));
    }
    if (impact.blocked && impact.blocked.length) {
      box.append(node('div', 'sn-note', 'Google already blocks this query '
        + 'here, through: ' + impact.blocked.map(function (b) {
          return b.text + ' (' + b.matchType + ', ' + b.level + ')';
        }).join('; ') + '. Adding it again changes nothing.'));
    } else if (impact.blockedState === 'unknown') {
      box.append(node('div', 'sn-unknown', 'Whether Google already blocks this '
        + 'query could not be established'
        + (impact.blockedCoverage === 'truncated'
           ? ' because the read reached its row limit' : '')
        + '. It is not known to be unblocked.'));
    }
    (impact.protected || []).forEach(function (p) {
      box.append(node('div', 'sn-guard', p));
    });
    if (impact.capped) {
      box.append(node('div', 'sn-unknown', 'The destination report reached its '
        + 'row limit, so more queries may be affected than are counted here.'));
    }
    if (impact.examples && impact.examples.length) {
      var table = document.createElement('table');
      var header = table.insertRow();
      ['Query also blocked', 'Spend', 'Clicks', 'Conversions']
        .forEach(function (h) {
          var th = document.createElement('th');
          th.textContent = h; header.append(th);
        });
      impact.examples.forEach(function (e) {
        var r = table.insertRow();
        [e.term, money(e.cost), num(e.clicks), num(e.conversions)]
          .forEach(function (v) { r.insertCell().textContent = v; });
      });
      var scroll = node('div', 'sn-scroll');
      scroll.append(table);
      box.append(scroll);
    }
    if (impact.lastMeasured) box.append(this.lastMeasured(impact.lastMeasured));
    var notes = node('div', 'sn-notes');
    if (impact.blockedScope) notes.append(node('small', null, impact.blockedScope));
    if (impact.note) notes.append(node('small', null, impact.note));
    box.append(notes);
    return box;
  };

  /* Round 132: the last measured negative in this destination, as its
     follow up recorded it: the sentence, the other changes flag, the
     finding and where to read it. */
  Editor.prototype.lastMeasured = function (last) {
    var box = node('div', 'sn-last');
    box.append(node('h4', null, 'Last measured negative here'));
    box.append(node('p', null, (last.applied_day ? 'Applied ' + last.applied_day + '. ' : '')
      + (last.sentence || 'Measured.')));
    if (last.confounded) {
      box.append(node('div', 'sn-unknown', 'Other changes of the same kind sat in '
        + 'its windows; read them before relying on it.'));
    }
    if (last.mechanism && last.mechanism.note) box.append(node('small', null, last.mechanism.note));
    if (last.scope_drift) box.append(node('small', null, last.scope_drift));
    if (last.finding) {
      box.append(node('small', null, 'Finding: ' + (last.finding.status || '')
        + (last.finding.cited ? ', cited by ' + last.finding.cited + ' later analysis runs' : '')));
    }
    if (last.href) {
      var a = node('a', 'lp-open', 'Open its follow up');
      a.href = last.href;
      box.append(a);
    }
    return box;
  };

  Editor.prototype.review = function () {
    var self = this;
    if (this.busy) return;
    var rows = this.rows.filter(function (r) { return r.on && r.text.trim(); });
    var dests = this.selectedDestinations;
    var status = this.$('neg-status'), results = this.$('neg-results');
    this.ready = [];
    results.replaceChildren();
    if (!rows.length || !dests.length) {
      status.textContent = 'Select at least one term and one destination.';
      return;
    }
    if (rows.length > 20 || dests.length > 10) {
      status.textContent = 'Review up to 20 terms and 10 destinations at a time.';
      return;
    }
    /* The plan is snapshotted here. Whatever is typed next belongs to the
       next generation and cannot reach this batch's results. */
    var mine = this.bump();
    this.batchId = newBatchId();
    var jobs = [];
    rows.forEach(function (row) {
      dests.forEach(function (dest) {
        jobs.push({text: String(row.text).trim(), matchType: row.matchType,
                   origin: row.origin,
                   dest: {type: dest.type, id: String(dest.id),
                          name: dest.name}});
      });
    });
    this.$('neg-review').disabled = true;
    this.$('neg-apply').disabled = true;
    this.lock(true);
    status.textContent = 'Checking each change against the account…';
    var chain = Promise.resolve();
    jobs.forEach(function (job) {
      chain = chain.then(function () { return self.reviewOne(job, results, mine); });
    });
    chain.then(function () {
      if (self.generation !== mine) {
        status.textContent = 'The editor changed while this was running, so '
          + 'these results were discarded. Review again.';
        return;
      }
      status.textContent = self.ready.length + ' of ' + jobs.length
        + ' changes validated by Google. Read each impact before approving.';
      self.$('neg-apply').disabled = self.ready.length === 0;
    }).finally(function () {
      self.lock(false);
      var button = self.$('neg-review');
      if (button) button.disabled = false;
    });
  };

  Editor.prototype.reviewOne = function (job, results, mine) {
    var self = this;
    if (this.generation !== mine) return Promise.resolve();
    var card = node('article', 'sn-result');
    card.append(node('strong', null, job.text + ' · ' + job.matchType
      + ' → ' + job.dest.name));
    results.append(card);
    var payload = {rows: [{text: job.text, matchType: job.matchType}],
                   destinations: [{type: job.dest.type, id: job.dest.id}]};
    var prepare = null;   /* round 1012: kept for a second confirmation */
    return this.post('/negative-impact', payload).catch(function (e) {
      return {state: 'unavailable', reason: e.message};
    }).then(function (impact) {
      if (self.generation !== mine) return null;
      card.append(self.impactPanel(impact));
      /* Round 142: an impact that was not read in full stops here. The
         server refuses it too; this only says so sooner. */
      if (!impact || impact.state !== 'estimated' || impact.capped) {
        return {items: [{error: 'its impact was not read in full, so it was not prepared. Read it again or '
          + 'choose a narrower destination.'}]};
      }
      prepare = {rows: payload.rows, destinations: payload.destinations, batchId: self.batchId};
      if (job.origin) prepare.origin = job.origin;
      return self.post('/negative-prepare', prepare).catch(function (e) {
        return {items: [{error: e.message}]};
      });
    }).then(function (out) {
      if (self.generation !== mine || !out) {
        card.append(node('p', 'sn-verdict bad', 'Discarded: the editor changed '
          + 'while this change was being checked. Nothing was approved.'));
        return;
      }
      var result = (out.items || [])[0] || {};
      var verdict = node('p', 'sn-verdict');
      if (result.approval && result.googleValidate && result.googleValidate.ok) {
        self.ready.push({approval: result.approval, verdict: verdict, item: result.item,
                         batchId: self.batchId, card: card, generation: mine});
        verdict.textContent = 'Google validated this change. Awaiting your approval.';
        verdict.classList.add('ok');
      } else {
        verdict.textContent = 'Not validated: ' + (result.error
          || (result.compile && result.compile.error)
          || (result.googleValidate && result.googleValidate.error)
          || 'unavailable');
        verdict.classList.add('bad');
      }
      card.append(verdict);
      if (result.confirm === 'conversions') self.confirmConverted(card, verdict, prepare, mine);
      if (result.originNote) card.append(node('p', 'sn-note', result.originNote));
      else if (result.origin && result.approval) {
        card.append(node('small', 'sn-note', 'Followed on its search term: '
          + 'read back from the account, then measured before and after.'));
      }
    });
  };

  /* Round 1012 (connectors review O3): the server holds a negative that
     would have blocked converting queries until the person confirms it a
     second time. One button, one more prepare with confirm_conversions. */
  Editor.prototype.confirmConverted = function (card, verdict, prepare, mine) {
    var self = this;
    var button = node('button', 'button sw-btn sn-confirm', 'Block them too and prepare');
    button.type = 'button';
    button.addEventListener('click', function () {
      if (self.generation !== mine || self.busy) return;
      button.disabled = true;
      verdict.textContent = 'Preparing with your second confirmation…';
      verdict.classList.remove('bad');
      var again = {rows: prepare.rows, destinations: prepare.destinations, batchId: prepare.batchId,
                   confirm_conversions: true};
      if (prepare.origin) again.origin = prepare.origin;
      self.post('/negative-prepare', again).catch(function (e) {
        return {items: [{error: e.message}]};
      }).then(function (out) {
        if (self.generation !== mine) {
          verdict.textContent = 'Discarded: the editor changed while this change was being checked. Nothing was approved.';
          verdict.classList.add('bad');
          return;
        }
        var result = ((out || {}).items || [])[0] || {};
        if (result.approval && result.googleValidate && result.googleValidate.ok) {
          self.ready.push({approval: result.approval, verdict: verdict, item: result.item,
                           batchId: prepare.batchId, card: card, generation: mine});
          verdict.textContent = 'Google validated this change. Awaiting your approval.';
          verdict.classList.add('ok');
          button.remove();
          var apply = self.$('neg-apply');
          if (apply) apply.disabled = false;
        } else {
          verdict.textContent = 'Not validated: ' + (result.error
            || (result.compile && result.compile.error)
            || (result.googleValidate && result.googleValidate.error)
            || 'unavailable');
          verdict.classList.add('bad');
          button.disabled = false;
        }
      });
    });
    card.append(button);
  };

  Editor.prototype.apply = function () {
    var self = this;
    if (this.busy) return;
    var status = this.$('neg-status');
    var mine = this.generation;
    /* Tokens come off the state before any request goes out, so a second
       click cannot send the same single use approval twice. */
    var pending = this.ready.splice(0, this.ready.length)
      .filter(function (item) { return item.generation === mine; });
    if (!pending.length) {
      status.textContent = 'Nothing is validated. Review the changes first.';
      return;
    }
    this.$('neg-apply').disabled = true;
    this.$('neg-review').disabled = true;
    this.lock(true);
    status.textContent = 'Applying the approved changes…';
    var chain = Promise.resolve(), done = 0, failed = 0, unknown = 0;
    pending.forEach(function (item) {
      chain = chain.then(function () {
        return self.post('/negative-apply', {approval: item.approval, batchId: item.batchId, item: item.item})
          .then(function (out) {
            /* A 200 is not an outcome. The gate marks the approval APPLIED
               only after Google confirmed the mutation. */
            if (out && out.state === 'APPLIED') {
              done += 1;
              /* Round 148: "Applied, confirmed by reading the account" when
                 Google's answer was lost and the account showed it. */
              item.verdict.textContent = out.reason || 'Applied to the account.';
              item.verdict.className = 'sn-verdict ok';
            } else {
              unknown += 1;
              item.verdict.textContent = 'The account did not confirm this '
                + 'change. Read it back before retrying it.';
              item.verdict.className = 'sn-verdict bad';
              self.readbackButton(item);
            }
          }).catch(function (e) {
            var d = e.data || {};
            /* Round 148: Google refused it. Nothing was applied, and the
               change can be reviewed again right away. */
            if (d.state === 'refused') {
              failed += 1;
              item.verdict.textContent = d.reason || e.message;
              item.verdict.className = 'sn-verdict bad';
              return;
            }
            if (d.state === 'unknown' || /did not confirm|did not answer/i.test(e.message)) {
              unknown += 1;
              item.verdict.textContent = d.reason || ('Unconfirmed: ' + e.message);
              item.verdict.className = 'sn-verdict bad';
              self.readbackButton(item);
              self.stopButton(item);
              return;
            }
            failed += 1;
            item.verdict.textContent = 'Not applied: ' + e.message;
            item.verdict.className = 'sn-verdict bad';
          });
      });
    });
    chain.then(function () {
      status.textContent = done + ' applied, ' + failed + ' refused, '
        + unknown + ' unconfirmed. Each change stands on its own; a failure '
        + 'here did not undo the others. Reviewing again prepares fresh '
        + 'approvals, because each one is single use.';
      self.lock(false);
      var again = self.$('neg-review');
      if (again) again.disabled = false;
      if (typeof self.ctx.onApplied === 'function') self.ctx.onApplied(done);
    });
  };

  /* Round 142: an unconfirmed change is read back from the account, never
     sent again blind. Applied when the negative is there; when it is not,
     it can be reviewed again. */
  /* Round 142b: after checking Google Ads, someone with setup access can release a
     change still unconfirmed, with what they checked. The server allows it
     to setup access only (owner, admin, manager) and logs it; nothing is sent. */
  Editor.prototype.releaseBox = function (item, readButton) {
    var self = this;
    var box = node('div', 'sn-release');
    var why = node('input', 'sn-release-why');
    why.type = 'text'; why.maxLength = 300;
    why.setAttribute('aria-label', 'What you checked in Google Ads');
    why.placeholder = 'What you checked in Google Ads';
    var go = node('button', 'button sw-btn', 'Release it');
    go.type = 'button';
    go.onclick = function () {
      go.disabled = true;
      self.post('/negative-release', {batchId: item.batchId, item: item.item, why: why.value}).then(function (out) {
        item.verdict.textContent = out.reason || out.state;
        box.remove(); if (readButton) readButton.remove();
      }).catch(function (e) { item.verdict.textContent = 'Not released: ' + e.message; go.disabled = false; });
    };
    box.append(why, go);
    return box;
  };

  Editor.prototype.readbackButton = function (item) {
    var self = this, rel = null;
    if (!item.card || !item.item) return;
    var b = node('button', 'button sw-btn', 'Read it back from the account');
    b.type = 'button';
    b.onclick = function () {
      b.disabled = true;
      self.post('/negative-readback', {batchId: item.batchId, item: item.item}).then(function (out) {
        item.verdict.textContent = out.reason || out.state;
        item.verdict.className = 'sn-verdict ' + (out.state === 'applied' ? 'ok' : 'bad');
        if (out.state !== 'unknown') {
          b.remove(); if (rel) rel.remove();
          if (out.state === 'applied' && item.stop) item.stop.remove();
        }
        else { b.disabled = false; if (!rel) { rel = self.releaseBox(item, b); item.card.append(rel); } }
      }).catch(function (e) {
        item.verdict.textContent = 'Not read back: ' + e.message;
        b.disabled = false;
      });
    };
    item.card.append(b);
  };

  /* Round 148: the person changed their mind. An unconfirmed or absent
     change is withdrawn: it can be reviewed again, nothing is sent again,
     and the Brain's pass says so if it appears in the account within
     seven days. */
  Editor.prototype.stopButton = function (item) {
    var self = this;
    if (!item.card || !item.item || item.stop) return;
    var b = node('button', 'button sw-btn', 'Stop this change');
    b.type = 'button';
    b.onclick = function () {
      b.disabled = true;
      self.post('/negative-withdraw', {batchId: item.batchId, item: item.item}).then(function (out) {
        item.verdict.textContent = out.reason || out.state;
        item.verdict.className = 'sn-verdict';
        b.remove();
        item.card.querySelectorAll('button').forEach(function (x) { x.remove(); });
        item.card.querySelectorAll('.sn-release').forEach(function (x) { x.remove(); });
      }).catch(function (e) {
        item.verdict.textContent = 'Not stopped: ' + e.message;
        b.disabled = false;
      });
    };
    item.stop = b;
    item.card.append(b);
  };

  global.SeptemberNegativeActions = {
    open: function (root, rows, ctx) {
      if (!root) return null;
      return new Editor(root, rows, ctx).open();
    },
    Editor: Editor
  };
}(window));
