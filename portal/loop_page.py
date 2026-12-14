"""The follow up drawer and lists (round 124). Pure: records in, HTML out.

One pattern everywhere a follow up appears (Codex's full circle build, "one
interaction pattern across the platform"): five steps,

    Evidence -> Decision -> Action -> Observation -> Next assessment

in a drawer that opens over the page it was opened from, so the report
stays where it is (its dates, campaign, lens and scroll), and closes back to
the button that opened it. A client viewer reads the same steps with no
controls; the agency decides.
"""
from __future__ import annotations

import datetime as dt
import html
import re
import urllib.parse

try:
    import loops as LO
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO

e = html.escape
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
ACTION_LABEL = {"queued": "Waiting to run", "assigned": "With a person", "applied": "Asked for, waiting for the read",
                "unknown": "Sent, no answer yet", "failed": "Failed, trying again", "blocked": "Blocked",
                "verified": "Confirmed by a read",
                # Round 132: a change an approval path applied, read back.
                "delivered": "In the account, confirmed by a read back",
                "unverified": "Not confirmed in the account"}
READBACK_LABEL = {"pending": "Waiting to be read back", "verified": "Read back: the account shows it",
                  "mismatch": "Read back: the account does not show it", "uncertain": "Not reconciled yet",
                  "unverified": "Could not be read back"}
MEASURE_LABEL = {"waiting_readback": "Waiting for the account to show the change", "scheduled": "Scheduled",
                 "provisional": "Provisional", "mature": "Measured", "inconclusive": "Inconclusive",
                 "cancelled": "Not measured"}
FINDING_LABEL = {"candidate": "Candidate, waiting for a person", "provisional": "Accepted, provisional",
                 "confirmed": "Confirmed", "retired": "Retired", "declined": "Declined"}
TONE = {"open": "warn", "acting": "info", "watching": "muted", "deferred": "muted", "rejected": "muted",
        "blocked": "bad", "resolved": "ok", "closed": "muted"}


def when(stamp) -> str:
    try:
        t = dt.datetime.fromisoformat(str(stamp or "").replace("Z", "+00:00"))
    except ValueError:
        return ""
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    t = t.astimezone(dt.timezone.utc)
    return f"{MONTHS[t.month - 1]} {t.day}, {t.strftime('%H:%M')} UTC"


def day(stamp) -> str:
    try:
        d = dt.date.fromisoformat(str(stamp or "")[:10])
    except ValueError:
        return ""
    return f"{MONTHS[d.month - 1]} {d.day}"


def href(slug: str, lid: str, k: str = "") -> str:
    q = urllib.parse.urlencode({"k": k}) if k else ""
    return f"/c/{urllib.parse.quote(slug)}/loops/{urllib.parse.quote(lid)}" + (f"?{q}" if q else "")


def chip(rec: dict) -> str:
    s = rec.get("state") or "open"
    return f"<span class='lp-chip lp-t-{TONE.get(s, 'muted')}'>{e(LO.STATE_LABEL.get(s, s))}</span>"


_RAW_KEY_TITLE = re.compile(r"^([^:]{1,60}): (\d{3,}):(.+)$", re.S)
GROUP_AFTER = 3  # round 134: more than this many of one kind collapse into one line


def shown_title(rec: dict) -> str:
    """The title a person reads. A follow up opened by a change before round
    134 stored "Search term: <ad group id>:<text>"; the id is not shown."""
    t = str((rec or {}).get("title") or "")
    m = _RAW_KEY_TITLE.match(t)
    return f"{m.group(1)}: \u201c{m.group(3)}\u201d" if m else t


def opener(slug: str, rec: dict, k: str = "", label: str = "") -> str:
    """The button a report puts beside what it shows. A link without
    JavaScript (the full page), the drawer with it (workspace.js)."""
    lid = str(rec.get("id") or "")
    text = label or ("Follow up" if rec.get("state") in LO.LIVE else "History")
    return (f"<a class='lp-open' href='{e(href(slug, lid, k), quote=True)}' data-loop='{e(lid, quote=True)}' "
            f"data-loop-title='{e(shown_title(rec) or 'Follow up', quote=True)}'>{chip(rec)}"
            f"<span>{e(text)}</span></a>")


def _step(name: str, state: str, body: str) -> str:
    return f"<li class='lp-step lp-{state}'><h3>{e(name)}</h3>{body}</li>"


def _evidence(rec: dict) -> str:
    ev = rec.get("evidence") or {}
    lines = "".join(f"<li>{e(x)}</li>" for x in ev.get("lines") or [])
    trail = rec.get("trail") or []
    earlier = ""
    if trail:
        earlier = ("<details class='lp-trail'><summary>Earlier reads</summary><ol>"
                   + "".join(f"<li><b>{e(when(t.get('at')))}</b> "
                             + e("; ".join(t.get("lines") or []) or "read") + "</li>"
                             for t in reversed(trail[-8:]))
                   + "</ol></details>")
    return (f"<p>{e(rec.get('sentence') or '')}</p>"
            + (f"<ul class='lp-lines'>{lines}</ul>" if lines else "")
            + f"<p class='lp-meta'>Read {e(when(ev.get('at')))}"
            + (f" &middot; open since {e(day(rec.get('opened_at')))}" if rec.get("opened_at") else "")
            + (f" &middot; came back {int(rec['reopened'])} time{'s' if int(rec['reopened']) != 1 else ''}"
               if int(rec.get("reopened") or 0) else "") + "</p>" + earlier)


def _decision(rec: dict, form: str) -> str:
    d = rec.get("decision")
    if d:
        who = "Standing policy" if d.get("by") == "policy" else d.get("by") or "Someone"
        text = (f"<p><b>{e(LO.DECISION_LABEL.get(d.get('kind'), d.get('kind') or ''))}</b> &middot; {e(who)}, "
                f"{e(when(d.get('at')))}</p>" + (f"<p>{e(d.get('reason'))}</p>" if d.get("reason") else "")
                + (f"<p class='lp-meta'>Back on {e(day(d.get('review_at')))} if it is still there.</p>"
                   if d.get("review_at") and rec.get("state") not in ("resolved", "closed") else ""))
    elif rec.get("state") in ("resolved", "closed"):
        text = "<p class='lp-meta'>No decision was needed.</p>"
    else:
        text = "<p>Waiting for a decision.</p>"
    return text + form


def _action(rec: dict, form: str, slug: str = "", token: str = "") -> str:
    a = rec.get("action")
    rec_ = rec.get("recommend") or {}
    if not a:
        if rec_.get("label"):
            return (f"<p class='lp-meta'>The fix on offer: {e(rec_['label'])}"
                    + (" (it runs automatically; nothing in the account changes)" if rec_.get("automatic") else "")
                    + ".</p>" + form)
        return "<p class='lp-meta'>Nothing to run for this one; a later read decides it.</p>" + form
    state = a.get("state") or ""
    body = f"<p><b>{e(a.get('label') or 'The fix')}</b> &middot; {e(ACTION_LABEL.get(state, state))}</p>"
    if a.get("href") and state == "assigned":
        body += f"<p><a class='lp-go' href='{e(a['href'], quote=True)}' data-turbo-frame='_top'>Open where the fix is</a></p>"
    receipt = a.get("receipt") or {}
    if receipt:
        bits = [f"{k}: {v}" for k, v in receipt.items() if k in ("asked", "days", "answer", "number", "run_id")]
        body += f"<p class='lp-meta'>Receipt: {e('; '.join(str(b) for b in bits))}</p>"
    if int(a.get("attempts") or 0):
        body += (f"<p class='lp-meta'>Tried {int(a['attempts'])} of {LO.MAX_ATTEMPTS}"
                 + (f"; next {e(when(a.get('next_at')))}" if a.get("next_at") and state not in ("verified", "blocked") else "")
                 + "</p>")
    if a.get("why"):
        body += f"<p class='lp-meta'>{e(a['why'])}</p>"
    return body + _changes(rec, slug, token) + form


def person_check_form(slug: str, c: dict, token: str) -> str:
    """Round 149 corrections (Jefe Oct 4): a change whose answer was lost and
    that no read can settle any more waits on a person. The way out: "I
    checked the account", there or not there, posted with the person's own
    token to the lost answer check (lost_answers.answer)."""
    run = str(c.get("run_id") or "")
    if not slug or not run or not re.fullmatch(r"[A-Za-z0-9_]{4,120}", run):
        return ""
    url = f"/c/{urllib.parse.quote(slug)}/lost/{urllib.parse.quote(run)}"
    if not token:
        return (f"<p class='lp-meta'>No answer from the platform and it cannot be read back: "
                f"<a href='{e(url, quote=True)}' data-turbo-frame='_top'>check the account and answer</a>.</p>")
    return (f"<form method='post' action='{e(url, quote=True)}' class='lp-form lp-check' data-turbo-frame='_top'>"
            f"<input type='hidden' name='csrf' value='{e(token, quote=True)}'>"
            "<p class='lp-meta'>The platform did not answer and no read can confirm this change. It is not sent "
            "again until a person checks the account.</p><div class='lp-choices'>"
            "<span class='lp-meta'>I checked the account:</span>"
            "<button class='lp-btn' name='answer' value='there'>It is there</button>"
            "<button class='lp-btn ghost' name='answer' value='absent'>It is not there</button></div></form>")


def _changes(rec: dict, slug: str = "", token: str = "") -> str:
    """Round 132: each change an approval path applied, newest first: the
    path, the run id, the first resource the platform returned and whether
    the account shows it."""
    changes = list(rec.get("changes") or [])[-5:]
    if not changes:
        return ""
    rows = ""
    for c in reversed(changes):
        rb = c.get("readback") or {}
        names = (c.get("receipt") or {}).get("resource_names") or []
        path = str(LO.PATH_LABEL.get(c.get("path"), c.get("path") or ""))
        bits = [path[:1].upper() + path[1:]]
        if c.get("run_id"):
            bits.append(f"run {c['run_id']}")
        if names:
            bits.append(str(names[0]) + (f" and {len(names) - 1} more" if len(names) > 1 else ""))
        bits.append(READBACK_LABEL.get(rb.get("state"), rb.get("state") or ""))
        why = f"<span class='lp-meta'>{e(rb.get('why'))}</span>" if rb.get("why") else ""
        check = ""
        lost = (c.get("after") or {}).get("delivery") == "unknown"
        if lost and rb.get("state") == "unverified":
            check = person_check_form(slug, c, token)
        elif lost and (c.get("person_check") or {}).get("by"):
            pc = c["person_check"]
            check = (f"<span class='lp-meta'>Checked in the account by {e(pc.get('by'))} "
                     f"{e(when(pc.get('at')))}: {e(pc.get('answer') or '')}.</span>")
        rows += (f"<li><b>{e(day(c.get('applied_day')) or c.get('applied_day') or '')}</b> "
                 f"{e(' · '.join(b for b in bits if b))}{why}{check}</li>")
    return f"<ul class='lp-changes' aria-label='Changes applied'>{rows}</ul>"


def _observation(rec: dict, findings: dict | None = None, form=None) -> str:
    obs = rec.get("observation") or {}
    kind = LO.KINDS.get(rec.get("kind"), {})
    if obs.get("state") == "observed":
        head = (f"<p><b>{e(obs.get('result') or 'Observed')}</b></p>"
                f"<p class='lp-meta'>Read {e(when(obs.get('at')))}</p>")
    elif obs.get("state") == "measured":
        head = (f"<p><b>{e(obs.get('result') or 'Measured')}</b></p>"
                f"<p class='lp-meta'>Read {e(when(obs.get('at')))}</p>")
    else:
        head = f"<p>Watching: {e(kind.get('watch') or 'the next read')}</p>"
    return head + _measurement(rec, findings or {}, form)


def _value(window, metric) -> str:
    v = (window or {}).get(metric) if isinstance(window, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return "not read"
    return f"{v:,.2f}"


def _measurement(rec: dict, findings: dict, form) -> str:
    """Round 132: how the latest change is measured: its windows, the metric,
    before against after, the verdict, the confounders (never hidden), the
    mature day, and the candidate finding with its review controls."""
    c = next((x for x in reversed(rec.get("changes") or []) if (x.get("measurement") or {}).get("state")), None)
    if not c:
        return ""
    m = c.get("measurement") or {}
    spec = m.get("spec") or {}
    metric = str(spec.get("metric") or "")
    label = str(spec.get("label") or metric.replace("_", " ") or "The result")
    state = m.get("state") or ""
    out = f"<div class='lp-measure'><p><b>{e(label[:1].upper() + label[1:])}</b> &middot; " \
          f"{e(MEASURE_LABEL.get(state, state))}</p>"
    w = m.get("windows") or {}
    if w:
        b, f = w.get("baseline") or {}, w.get("followup") or {}
        out += (f"<p class='lp-meta'>Before: {e(day(b.get('start')))} to {e(day(b.get('end')))} &middot; "
                f"After: {e(day(f.get('start')))} to {e(day(f.get('end')))} &middot; first read "
                f"{e(day(m.get('first_read')))} &middot; mature on {e(day(m.get('mature_on')))}</p>")
    if state in ("mature", "inconclusive") and (m.get("baseline") or m.get("followup")):
        vname = str(spec.get("volume") or "")

        def vol(win):
            v = (win or {}).get("volume") if isinstance(win, dict) else None
            return f" ({v:,.0f} {vname})" if vname and isinstance(v, (int, float)) and not isinstance(v, bool) else ""
        out += (f"<p>Before {e(_value(m.get('baseline'), metric))}{e(vol(m.get('baseline')))} &middot; "
                f"After {e(_value(m.get('followup'), metric))}{e(vol(m.get('followup')))}</p>")
    if state in ("mature", "inconclusive", "cancelled") and m.get("why"):
        out += f"<p>{e(m['why'])}</p>"
    elif state == "provisional" and (m.get("preview") or {}).get("why"):
        out += f"<p class='lp-meta'>{e(m['preview']['why'])}</p>"
    conf = m.get("confounders") or []
    if conf:
        rows = ""
        for x in conf[:12]:
            where = ("same scope" if x.get("same_scope") else "account level" if x.get("account_level")
                     else "elsewhere in the account")
            rows += (f"<li>{e(day(x.get('at')) + ': ' if x.get('at') else '')}{e(x.get('title') or '')} "
                     f"<span class='lp-meta'>({e(where)})</span></li>")
        out += (f"<p class='lp-meta'>Other changes in these windows"
                + (", one of the same kind in the same scope" if m.get("confounded") else "") + ":</p>"
                f"<ul class='lp-conf'>{rows}</ul>")
    fid = c.get("finding_id")
    f = findings.get(fid) if fid else None
    if f:
        status = f.get("status") or ""
        out += (f"<div class='lp-finding'><p><b>Finding</b> &middot; {e(FINDING_LABEL.get(status, status))}</p>"
                f"<p>{e(f.get('claim') or '')}</p>")
        line = corroboration_line(f.get("corroboration"))
        if line:   # round 826: the goal count read on the change's timeline mark, beside the claim
            out += f"<p class='lp-meta'>{e(line)}</p>"
        if status == "candidate" and form:
            out += form(f)
        out += "</div>"
    return out + "</div>"


def corroboration_line(corr) -> str:
    """Round 826 (circles audit Nov 14, rank 16): one plain line for a finding's mark
    read corroboration, or "" when it has none."""
    if not isinstance(corr, dict) or corr.get("source") != "mark_read":
        return ""
    pct, move = corr.get("pct"), corr.get("move")
    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or move not in ("up", "down", "flat"):
        return ""
    moved = "stayed flat" if move == "flat" else f"went {move} {abs(pct):.0f}%"
    when = f" from {day(corr.get('at'))}" if corr.get("at") else ""
    measured = str(corr.get("measured") or "the result's metric")
    verdict = {"agrees": "This agrees with the result.", "disagrees": "This points the other way from the result.",
               "neither": "This neither agrees nor disagrees with the result.",
               "context": f"Context only: the result is measured on {measured}, which the goal count alone does not "
                          "decide."}.get(corr.get("verdict"), "")
    return (f"Second read: the goal count on this change's timeline mark{when} {moved} "
            f"(the days before against the days after). {verdict}").strip()


def finding_form(action_url: str, token: str):
    """Round 132: accept or decline a candidate finding, for an agency person
    who can decide this follow up (their own token). Accepting closes no
    loop and changes no gate, threshold or amount."""
    if not token:
        return None

    def form(f: dict) -> str:
        ack = ("<label class='lp-ack'><input type='checkbox' name='ack' value='1'> I have read the other changes in "
               "these windows</label>") if f.get("confounded") else ""
        return (f"<form method='post' action='{e(action_url, quote=True)}' class='lp-form'>"
                f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
                f"<input type='hidden' name='finding' value='{e(str(f.get('id') or ''), quote=True)}'>"
                f"<label>Why, in one line<input name='reason' maxlength='500' placeholder='The next person reads this'>"
                f"</label>{ack}<p class='lp-meta'>An accepted finding is context the next recommendation may cite; it "
                f"never changes a gate, a threshold or an amount.</p><div class='lp-choices'>"
                f"<button class='lp-btn' name='do' value='accept_finding'>Accept as provisional</button>"
                f"<button class='lp-btn ghost' name='do' value='decline_finding'>Decline</button></div></form>")
    return form


def _next(rec: dict) -> str:
    n = rec.get("next") or {}
    if rec.get("state") in ("resolved", "closed"):
        return ("<p>Nothing is due. If a later read shows it again, this follow up reopens with its history.</p>")
    return (f"<p>{e(n.get('what') or 'The next read')}</p>"
            + (f"<p class='lp-meta'>{e(day(n.get('at')))}</p>" if n.get("at") else ""))


def decision_form(action_url: str, token: str, rec: dict) -> str:
    """The choices, when the viewer may decide. Reason is required for
    keep and not a problem; a defer needs its day (loops.decide checks)."""
    if not token or rec.get("state") in ("resolved", "closed"):
        return ""
    rec_ = rec.get("recommend") or {}
    fix = (f"<button class='lp-btn' name='do' value='apply'>{e(rec_.get('label') or 'Fix it')}</button>"
           if rec_.get("kind") and rec.get("state") in ("open", "watching", "deferred", "rejected") else "")
    # Round 132: the kind's own review day is the one chosen unless the
    # person picks another (a kept search term comes back after 21 days).
    standing = LO.review_days_for(rec.get("kind"))
    form = (f"<form method='post' action='{e(action_url, quote=True)}' class='lp-form'>"
            f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
            f"<label>Why, in one line<input name='reason' maxlength='500' placeholder='The next person reads this'></label>"
            f"<label>Look again in<select name='days'>"
            + "".join(f"<option value='{d}'{' selected' if d == standing else ''}>{d} day{'s' if d != 1 else ''}"
                      f"</option>" for d in sorted({1, 3, 7, 14, 30, 60, 90, standing}))
            + "</select></label><p class='lp-meta'>Not a problem holds until the evidence changes; the other "
              "choices come back on that day if it is still there.</p><div class='lp-choices'>" + fix
            + "<button class='lp-btn ghost' name='do' value='watch'>Watch it</button>"
              "<button class='lp-btn ghost' name='do' value='keep'>Keep as is</button>"
              "<button class='lp-btn ghost' name='do' value='defer'>Decide later</button>"
              "<button class='lp-btn ghost' name='do' value='reject'>Not a problem</button></div></form>")
    if rec.get("decision"):
        # Decided already: the choice is there to change, folded away.
        return f"<details class='lp-change'><summary>Change the decision</summary>{form}</details>"
    return form


def retry_form(action_url: str, token: str, rec: dict) -> str:
    if not token or rec.get("state") != "blocked" or not rec.get("action"):
        return ""
    return (f"<form method='post' action='{e(action_url, quote=True)}' class='lp-form'>"
            f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
            f"<button class='lp-btn' name='do' value='retry'>Try the fix again</button></form>")


def drawer(rec: dict, *, slug: str, action_url: str, token: str, msg: str = "", k: str = "",
           links: dict | None = None, findings: dict | None = None, review: bool = False) -> str:
    """The drawer's body, inside its own turbo frame (the form posts inside
    it, so a decision never reloads the page underneath). Round 132:
    `findings` are the candidate findings of its changes ({id: finding});
    `review` says the viewer is an agency person who may decide, and only
    then are the accept and decline controls drawn."""
    lid = str(rec.get("id") or "")
    kind = LO.KINDS.get(rec.get("kind"), {})
    state = rec.get("state") or "open"
    live = state in LO.LIVE
    order = ["evidence", "decision", "action", "observation", "next"]
    at = {"open": "decision", "acting": "action", "watching": "observation", "deferred": "next",
          "rejected": "next", "blocked": "action", "resolved": "observation", "closed": "next"}.get(state, "decision")
    i_now = order.index(at)
    def st(name):
        i = order.index(name)
        return "done" if i < i_now or not live else ("now" if i == i_now else "todo")
    # Round 136 (seen live on Example Nonprofit): a resolved follow up still led with
    # the problem as first read, as if it were still true. It now says it is
    # fixed, when and why, and the evidence is labelled as what was found.
    resolved = rec.get("state") == "resolved"
    steps = (_step("What was found" if resolved else "Evidence", st("evidence"), _evidence(rec))
             + _step("Decision", st("decision"), _decision(rec, decision_form(action_url, token, rec)
                                                           if state in ("open", "watching", "deferred", "rejected")
                                                           else ""))
             + _step("Action", st("action"), _action(rec, retry_form(action_url, token, rec), slug, token))
             + _step("Observation", st("observation"),
                     _observation(rec, findings, finding_form(action_url, token) if review else None))
             + _step("Next assessment", st("next"), _next(rec)))
    hist = "".join(f"<li><b>{e(when(h.get('at')))}</b> {e(h.get('what') or '')}"
                   + (f" <span class='lp-meta'>{e(h.get('by'))}</span>" if h.get("by") and h.get("by") not in ("system", "policy")
                      else "") + "</li>" for h in reversed((rec.get("history") or [])[-30:]))
    more = ""
    for label, url in (links or {}).items():
        if url:
            more += f"<a href='{e(url, quote=True)}' data-turbo-frame='_top'>{e(label)}</a>"
    viewer = "" if token else ("<p class='lp-meta lp-viewer'>Your agency decides this one; this is where it "
                               "stands.</p>")
    return (f"<turbo-frame id='loop-{e(lid, quote=True)}'>"
            f"<section class='lp' aria-labelledby='lp-t-{e(lid, quote=True)}'>"
            f"<header class='lp-head'><div class='lp-top'><span class='lp-kind'>{e(kind.get('label') or '')}</span>"
            f"{chip(rec)}</div><h2 id='lp-t-{e(lid, quote=True)}'>{e(shown_title(rec) or 'Follow up')}</h2>"
            + (f"<p class='lp-msg' role='status'>{e(msg)}</p>" if msg else "")
            + (f"<p class='lp-meta lp-resolved'><b>Fixed{' on ' + e(day(rec.get('resolved_at') or rec.get('state_at'))) if (rec.get('resolved_at') or rec.get('state_at')) else ''}.</b> "
               f"{e(rec.get('state_why') or 'The next read no longer found it.')}</p>" if resolved else "")
            + viewer + "</header>"
            f"<ol class='lp-steps'>{steps}</ol>"
            + (f"<nav class='lp-links' aria-label='Where this lives'>{more}</nav>" if more else "")
            + f"<details class='lp-history'><summary>History</summary><ol>{hist}</ol></details>"
            "</section></turbo-frame>")


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _result_row(r: dict, c: dict, n: int, slug: str, k: str) -> str:
    rb, m = _d(c.get("readback")), _d(c.get("measurement"))
    spec = _d(m.get("spec"))
    applied = str(c.get("applied_day") or "")
    path = str(LO.PATH_LABEL.get(str(c.get("path") or ""), c.get("path") or ""))
    what = str(LO.CHANGE_LABEL.get(str(c.get("kind") or ""), "") or "a change")
    head = (what[:1].upper() + what[1:] + (f" on {day(applied)}" if day(applied) else "")
            + (f" through {path}" if path else "") + (f" ({n} changes recorded)" if n > 1 else ""))
    back = READBACK_LABEL.get(str(rb.get("state") or ""), "") or "Not read back yet"
    label = str(spec.get("label") or str(spec.get("metric") or "").replace("_", " ") or "the result")
    state = str(m.get("state") or "")
    mline = (f"{e(label[:1].upper() + label[1:])} &middot; {e(MEASURE_LABEL.get(state, state))}" if state
             else "Not measured yet")
    # The engine's own sentence: the verdict is in it, and it says the
    # result was observed before and after, never proven (round 132).
    why = str(m.get("why") or "") if state in ("mature", "inconclusive", "cancelled") else ""
    if state == "provisional":
        why = str(_d(m.get("preview")).get("why") or "")
    return (f"<li class='lp-row lp-result lp-r-{e(str(r.get('state') or 'open'))}' "
            f"data-result='{e(state or 'none', quote=True)}'>"
            f"{opener(slug, r, k, label='Open')}<div><b>{e(shown_title(r))}</b>"
            f"<span>{e(head)} &middot; {e(back)}</span><span>{mline}</span>"
            + (f"<span>{e(why[:400])}</span>" if why else "") + "</div></li>")


def _applied_key(c) -> tuple:
    """(day applied, seconds applied) for ordering changes; ("", 0.0) when
    unknown. A time without a zone is read as UTC."""
    v = str(c.get("applied_day") or c.get("applied_at") or "")[:10]
    day = v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else ""
    at = 0.0
    try:
        t = dt.datetime.fromisoformat(str(c.get("applied_at") or "").replace("Z", "+00:00"))
        at = (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    return (day, at)


def results(recs: list[dict], slug: str, k: str = "", *, title: str = "Changes and results",
            limit: int = 20) -> str:
    """Round 368 (Meta 5 slice B3): read only, one row per follow up with a
    recorded change, newest change first: what was applied and through which
    path, whether the account shows it (the read back), how its result is
    measured and the engine's own sentence for it. "" when no follow up has a
    change. Nothing is computed here: every word comes from the record or
    the label tables above. A record that cannot be shown is left out on its
    own (review R368-3); the rest still show."""
    rows = []
    for r in recs or []:
        try:
            if not isinstance(r, dict):
                continue
            # Codex C368-2: a changes field that is not a list is this
            # record's own problem; the others still show.
            held = r.get("changes") or []
            if not isinstance(held, (list, tuple)):
                continue
            changes = [(i, c) for i, c in enumerate(held) if isinstance(c, dict)]
            if not changes:
                continue
            # Review R368-4: the change with the latest day applied, not the
            # last one recorded. Codex C368-1: on the same day, the later
            # time applied, then the later one recorded.
            i, c = max(changes, key=lambda ic: _applied_key(ic[1]) + (ic[0],))
            rows.append((_applied_key(c), r, c, len(changes)))
        except Exception:  # noqa: BLE001 - one malformed record is its own
            continue
    if not rows:
        return ""
    rows.sort(key=lambda x: x[0], reverse=True)
    items = ""
    for _applied, r, c, n in rows[:max(1, int(limit))]:
        try:
            items += _result_row(r, c, n, slug, k)
        except Exception:  # noqa: BLE001 - one malformed record is its own
            continue
    if not items:
        return ""
    more = (f"<p class='lp-meta'>The {int(limit)} newest of {len(rows)}.</p>" if len(rows) > int(limit) else "")
    return (f"<section class='lp-list lp-results' aria-label='{e(title, quote=True)}'><div class='lp-list-head'>"
            f"<h2>{e(title)}</h2><p>What was changed, whether the account shows it, and what the numbers did "
            "after.</p></div>"
            f"<ul>{items}</ul>{more}</section>")


def listing(recs: list[dict], slug: str, k: str = "", *, title: str = "Follow ups",
            empty: str = "Nothing is being followed up right now.", limit: int = 30,
            page: int | None = None, action=None) -> str:
    """A compact list for a page (the Brain, Connections): live ones first,
    then the last few resolved, each opening the drawer. Round 367: action,
    when given, is a function of a record that returns markup to put at the
    end of its row (Meta's Optimization page: the row's own next step)."""
    live = [r for r in recs if r.get("state") in LO.LIVE]
    done = [r for r in recs if r.get("state") not in LO.LIVE][:5]
    def row(r):
        a = r.get("action") or {}
        sub = (f"{ACTION_LABEL.get(a.get('state'), '')}: {a.get('label')}" if a.get("label") and r.get("state") == "acting"
               else (r.get("state_why") or r.get("sentence") or ""))
        more = ""
        if action is not None:
            try:
                more = action(r) or ""
            except Exception:  # noqa: BLE001 - the row keeps its drawer either way
                more = ""
        return (f"<li class='lp-row lp-r-{e(r.get('state') or 'open')}'>{opener(slug, r, k, label='Open')}"
                f"<div><b>{e(shown_title(r))}</b><span>{e(str(sub)[:220])}</span></div>{more}</li>")

    # Round 134 (seen live: 18 of 33 were Studio assets): past the first few
    # of one kind that needs a decision, the rest of that kind collapse into
    # one line that opens to them. Nothing is dropped and the counts stay.
    items = live + done
    size = max(1, int(limit))
    pages = max(1, (len(items) + size - 1) // size)
    current = min(max(1, page or 1), pages)
    start = (current - 1) * size if page is not None else 0
    selected = items[start:start + size]
    shown, extra = [], {}
    seen: dict = {}
    for r in selected:
        kind = str(r.get("kind") or "")
        seen[kind] = seen.get(kind, 0) + 1
        (extra.setdefault(kind, []) if seen[kind] > GROUP_AFTER and r.get("state") in LO.LIVE else shown).append(r)
    rows = "".join(row(r) for r in shown)
    for kind, more in extra.items():
        label = (LO.KINDS.get(kind) or {}).get("label") or kind
        rows += (f"<li class='lp-row lp-group'><details><summary>{len(more)} more {e(label.lower())} "
                 f"follow up{'s' if len(more) != 1 else ''}</summary><ul>{''.join(row(r) for r in more)}</ul>"
                 "</details></li>")
    counts = LO.open_count(recs)
    head = ", ".join(x for x in (f"{counts['need']} need a decision" if counts["need"] else "",
                                 f"{counts['acting']} being fixed" if counts["acting"] else "",
                                 f"{counts['blocked']} blocked" if counts["blocked"] else "",
                                 f"{counts['watching']} watched" if counts["watching"] else "") if x)
    def list_url(number=None):
        params = {"k": k} if k else {}
        if number is not None:
            params["page"] = number
        query = urllib.parse.urlencode(params)
        return f"/c/{urllib.parse.quote(slug, safe='')}/follow-ups" + (f"?{query}" if query else "")

    navigation = ""
    if page is None and len(items) > size:
        navigation = (f"<p class='lp-meta'>Showing {len(selected)} of {len(items)} available follow ups. "
                      f"<a href='{e(list_url(), quote=True)}'>View all follow ups</a></p>")
    elif page is not None and pages > 1:
        links = []
        if current > 1:
            links.append(f"<a href='{e(list_url(current - 1), quote=True)}' rel='prev'>Previous</a>")
        links.append(f"<span>Showing {start + 1} to {start + len(selected)} of {len(items)}</span>")
        if current < pages:
            links.append(f"<a href='{e(list_url(current + 1), quote=True)}' rel='next'>Next</a>")
        navigation = "<nav class='lp-meta' aria-label='Follow up pages'>" + " · ".join(links) + "</nav>"
    return (f"<section class='lp-list' aria-label='{e(title, quote=True)}'><div class='lp-list-head'><h2>{e(title)}</h2>"
            f"<p>{e(head or empty)}</p></div>"
            + (f"<ul>{rows}</ul>" if rows else "") + navigation + "</section>")
