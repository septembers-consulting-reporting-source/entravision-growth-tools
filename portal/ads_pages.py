"""The audit and budget workspace's pages (round 139): Overview, Audit,
Budgets and Quality score for one account, and the agency's grid of every
account. Pure renderers over the kept audit (ads_store) and a few warehouse
figures the routes read; nothing here reads an account.

Every number on these pages says where it came from and when: the audit's
own run (dated), Google's budget simulation (its dates), the warehouse's
recorded rows (through yesterday). What was not read says so.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import math
import urllib.parse

try:
    import ads_audit as AA
    import ads_insights as AI
    import ads_platforms as AP
    import ads_reads as AR
    import ga4_admin as GA
    import meta_audit as MA
    import search_policy as SP
    import workspace as WS
except ImportError:  # pragma: no cover - package layout
    from portal import (ads_audit as AA, ads_insights as AI, ads_platforms as AP, ads_reads as AR, ga4_admin as GA,
                        meta_audit as MA, search_policy as SP, workspace as WS)

e = html.escape
SEV_LABEL = {"critical": "Critical", "error": "Error", "recommendation": "Recommendation"}
SEV_PLURAL = {"critical": "Critical", "error": "Errors", "recommendation": "Recommendations"}
CAT_LABEL = dict(AA.CATEGORIES)
# Round 358 (Meta 4d): Meta's audit page reads Meta's own checks and
# categories (meta_audit), its one score (no money score) and its 7 day window.
META_BY_ID = {c["id"]: c for c in MA.META_CATALOG}
CAT_LABEL.update(dict(MA.META_CATEGORIES))
META_READ_WORDS = {"pixels": "the pixels", "custom_conversions": "custom conversions",
                   "adset_config": "the ad set settings", "adset_spend": "ad set spend",
                   "ads_7d": "the ads' 7 day results", "ad_rankings": "ad rankings",
                   "slices": "placement and audience results"}


def is_meta(c: dict) -> bool:
    return (c or {}).get("platform") == "meta"


def check_of(c: dict, cid: str) -> dict:
    """The catalog entry for a result: Meta's own on Meta's page."""
    return META_BY_ID[cid] if is_meta(c) else AA.BY_ID[cid]


def categories(c: dict) -> tuple:
    return MA.META_CATEGORIES if is_meta(c) else AA.CATEGORIES
STALE_HOURS = 36
# Round 141: the weakest parts Message Match works on (the ad and its page).
MM_PARTS = ("Landing page experience", "Ad relevance")
_SEV_SVG = {
    "critical": "<path d='M8 2l6.5 11.5h-13z'/><path d='M8 6.5v3.2M8 11.7v.1'/>",
    "error": "<circle cx='8' cy='8' r='6'/><path d='M8 4.8v3.6M8 10.9v.1'/>",
    "recommendation": "<path d='M9.8 2.5a3.2 3.2 0 0 0-3.3 4.3L2.6 10.7a1.3 1.3 0 0 0 1.8 1.8l3.9-3.9a3.2 3.2 0 0 0 4.3-3.3l-2 2-1.8-.3-.3-1.8z'/>",
    "pass": "<circle cx='8' cy='8' r='6'/><path d='M5.3 8.2l1.8 1.8 3.6-3.8'/>",
    "not_run": "<circle cx='8' cy='8' r='6'/><path d='M5.2 8h5.6'/>",
    "muted": "<path d='M4 6.5a4 4 0 0 1 8 0v3l1.2 2H2.8L4 9.5z'/><path d='M2.5 2.5l11 11'/>",
}


def sev_icon(kind: str) -> str:
    return (f"<svg class='ax-ico ax-ico-{e(kind)}' viewBox='0 0 16 16' width='16' height='16' aria-hidden='true' "
            "focusable='false' fill='none' stroke='currentColor' stroke-width='1.5' stroke-linecap='round' "
            f"stroke-linejoin='round'>{_SEV_SVG.get(kind, '')}</svg>")


def _f(v):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def money(v, cur="") -> str:
    v = _f(v)
    if v is None:
        return "unknown"
    return (f"{cur} " if cur else "") + f"{v:,.2f}"


def whole(v) -> str:
    v = _f(v)
    return "unknown" if v is None else f"{v:,.0f}"


def pct(v, digits=0) -> str:
    return AI.pct(v, digits)


def when(iso) -> str:
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return "never"
    return f"{t:%b} {t.day}, {t:%Y} at {t:%H:%M} UTC"


def ago(iso, now: dt.datetime) -> str:
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return "never"
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    s = max(0, (now - t).total_seconds())
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{round(s / 60)} minutes ago"
    if s < 36 * 3600:
        h = round(s / 3600)
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = round(s / 86400)
    return f"{d} day{'s' if d != 1 else ''} ago"


def stale(run: dict | None, now: dt.datetime) -> bool:
    try:
        t = dt.datetime.fromisoformat(str((run or {}).get("checked_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    return (now - t) > dt.timedelta(hours=STALE_HOURS)


def tone(p) -> str:
    p = _f(p)
    if p is None:
        return "muted"
    return "good" if p >= 85 else "warn" if p >= 60 else "bad"


def q(**params) -> str:
    return urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})


def _page_url(c: dict, page: str, **params) -> str:
    base = AP.href(c["platform"], page, c["slug"], c.get("key", ""))
    extra = q(**params)
    if not extra:
        return base
    return base + ("&" if "?" in base else "?") + extra


# ------------------------------------------------------------------ shared blocks

def score_card(kind: str, run: dict, cur: str) -> str:
    sc = (run.get("scores") or {}).get(kind) or {}
    p = sc.get("pct")
    if kind == "check":
        title, sub = "Check score", f"{sc.get('passed', 0)} of {sc.get('run', 0)} checks passed"
        explain = ("Checks passed out of the checks that ran. A check that could not run, does not apply or was "
                   "muted is left out and listed below, never counted as passed.")
    elif kind == "measurement":
        # Round 142 (Codex): tracking findings say how far the numbers can be
        # trusted. Their spend is shown here, apart, and never called a loss.
        title = "Measurement exposure"
        sub = f"{money(sc.get('exposed'), cur)} of {money(sc.get('total'), cur)} measured through a tracking finding"
        explain = ("Spend whose conversions are counted through an open tracking or configuration finding, such as "
                   "a lead counted every time. Not an estimate of loss: it says how far the reported results can be "
                   "trusted. It is kept out of the money score.")
        if sc.get("account_wide"):
            sub += " &middot; an account wide finding touches all of it"
        sub += " &middot; not an estimate of loss"
        width = max(0, min(100, _f(p) or 0))
        return (f"<article class='ax-scorecard ax-t-info' data-ax-score='measurement'>"
                f"<p class='ax-score-label'>{e(title)} <span class='ax-tip' tabindex='0' role='note' "
                f"aria-label='{e(explain, quote=True)}'>?<span class='ax-tip-pop' aria-hidden='true'>{e(explain)}"
                f"</span></span></p><p class='ax-score-n'>{'&ndash;' if p is None else str(int(p)) + '%'}</p>"
                f"<span class='ax-bar' aria-hidden='true'><i style='width:{width:.0f}%'></i></span>"
                f"<p class='ax-score-sub'>{sub}</p></article>")
    else:
        title = "Money score"
        sub = f"{money(sc.get('clear'), cur)} of {money(sc.get('total'), cur)} clear"
        explain = ("The share of the last 30 days' spend, on the campaigns running now, that no open critical or "
                   "error finding touches. An account wide finding touches every dollar; a campaign finding its "
                   "campaign; a finding below the campaign its own spend, counted once per campaign. "
                   "Recommendations never lower it, and tracking findings count as measurement exposure instead.")
        if sc.get("account_wide"):
            sub += " &middot; an account wide finding touches all of it"
    width = max(0, min(100, _f(p) or 0))
    return (f"<article class='ax-scorecard ax-t-{tone(p)}' data-ax-score='{kind}'>"
            f"<p class='ax-score-label'>{e(title)} <span class='ax-tip' tabindex='0' role='note' "
            f"aria-label='{e(explain, quote=True)}'>?<span class='ax-tip-pop' aria-hidden='true'>{e(explain)}</span></span></p>"
            f"<p class='ax-score-n'>{'&ndash;' if p is None else str(int(p)) + '%'}</p>"
            f"<span class='ax-bar' aria-hidden='true'><i style='width:{width:.0f}%'></i></span>"
            f"<p class='ax-score-sub'>{sub}</p></article>")


def run_line(c: dict, run: dict | None) -> str:
    """When the kept audit was made, over which days, and what it could not read."""
    now = c["now"]
    if not run or not run.get("checked_at"):
        att = (run or {}).get("last_attempt") or {}
        if att:
            return (f"<p class='ax-runline bad' role='status'>The last audit attempt, {e(ago(att.get('at'), now))}, could "
                    f"not read the account: {e(att.get('reason') or 'the campaign read did not answer')}.</p>")
        return ""
    w = run.get("window") or {}
    who = "the Brain's daily pass" if str(run.get("by") or "") in ("system", "autopilot") else run.get("by")
    span = f"the last {int(w.get('days') or MA.WINDOW_DAYS)} days" if is_meta(c) else "the 30 days"
    parts = [f"Checked {e(ago(run.get('checked_at'), now))} ({e(when(run.get('checked_at')))}) by {e(who)}",
             f"{span} {e(w.get('start', ''))} to {e(w.get('end', ''))}"]
    cls = "ax-runline"
    if stale(run, now):
        cls += " warn"
        parts.append("older than a day and a half, so run it again before acting on it")
    out = f"<p class='{cls}'>" + " &middot; ".join(parts) + ".</p>"
    errs = run.get("errors") or {}
    capped = [str(n) for n in run.get("capped") or []]
    failed = sorted(n for n in errs if n not in capped)
    if failed:
        said = (lambda n: META_READ_WORDS.get(n) or AR.label(n)) if is_meta(c) else AR.label
        out += (f"<p class='ax-runline warn'>Not read this run: {e(', '.join(said(n) for n in failed))}. The checks "
                "that need them say they could not run; nothing was counted as passed.</p>")
    if capped:
        # Round 140 (Codex's R139-C02): a list that fills one read may be
        # missing rows, so it is withheld, not judged in part.
        out += (f"<p class='ax-runline warn'>Too long to read whole this run: "
                f"{e(', '.join((META_READ_WORDS.get(n) or AR.label(n)) if is_meta(c) else AR.label(n) for n in sorted(capped)))}. Each filled the most rows one read takes, so "
                "the checks that need it say data needed instead of judging part of a list.</p>")
    att = run.get("last_attempt") or {}
    if att:
        out += (f"<p class='ax-runline bad' role='status'>A newer attempt, {e(ago(att.get('at'), now))}, could not read "
                f"the account ({e(att.get('reason') or 'the campaign read did not answer')}); this is the last good "
                "audit.</p>")
    if run.get("settings_read") is False:
        out += "<p class='ax-runline warn'>The muted checks could not be read, so every check counted this run.</p>"
    return out


def run_form(c: dict, label: str = "Run audit now") -> str:
    # Round 225 (review R225-1): Microsoft too. Round 178 built Run audit for
    # Microsoft, but this gate still hid the button, so no Microsoft audit
    # could start from the page.
    # Round 358: Meta too.
    if not c.get("author") or c["platform"] not in ("gads", "msads", "meta") or not c.get("connected"):
        return ""
    act = f"/c/{urllib.parse.quote(c['slug'])}/ads/{c['platform']}/audit/run"
    return (f"<form method='post' action='{e(act, quote=True)}' class='ax-inline' data-ax-run>"
            f"<input type='hidden' name='t' value='{e(c.get('token', ''), quote=True)}'>"
            f"<input type='hidden' name='back' value='{e(c.get('page', 'audit'), quote=True)}'>"
            f"<button class='btn' type='submit'>{e(label)}</button></form>")


def not_connected(c: dict) -> str:
    name = AP.label(c["platform"])
    if is_meta(c):
        # Round 358: Meta's audit names only Meta.
        return (f"<section class='card ax-empty'><h2>{e(name)} is not connected for {e(c['client_name'])}</h2>"
                "<p class='muted'>Connect the Meta ad account to audit it. Nothing is shown until an ad account is "
                "connected, because an empty account and an unread one are not the same thing.</p>"
                + f"<p><a class='btn' href='/c/{e(c['slug'], quote=True)}?tab=connections'>Open Connections</a></p>"
                + "</section>")
    other = "Google Ads" if c["platform"] == "msads" else "Microsoft Ads"
    return (f"<section class='card ax-empty'><h2>{e(name)} is not connected for {e(c['client_name'])}</h2>"
            f"<p class='muted'>These pages read {e(name)} the way they read {e(other)}: the same checks and two "
            f"scores on Audit, the same budget steps on Budgets, the same quality score views. Nothing is shown "
            f"until an account is connected, because an empty account and an unread one are not the same thing.</p>"
            + f"<p><a class='btn' href='/c/{e(c['slug'], quote=True)}?tab=connections'>Open Connections</a></p>"
            + "</section>")


def never_run(c: dict) -> str:
    att = ((c.get("run") or {}).get("last_attempt") or {})
    why = (f" The last attempt could not read the account: {e(att.get('reason') or '')}." if att else "")
    # Round 225 (review R225-1): the Brain's daily pass audits Google only.
    when_ = ("Microsoft audits run when a person presses Run audit; the daily pass does not run them yet."
             if c.get("platform") == "msads" else
             # Round 358: no daily pass runs Meta's audit yet.
             "Run the audit with the button. It reads the warehouse only, never Meta, and no daily pass runs it yet."
             if is_meta(c) else "The Brain's daily pass audits this account once a day.")
    return (f"<section class='card ax-empty'><h2>No audit yet</h2><p class='muted'>{when_}{why}</p>"
            + (run_form(c, "Run the first audit") if c.get("author") else "") + "</section>")


def _loop_cell(c: dict, kind: str | None, key: str) -> str:
    if not kind or not key:
        return ""
    return (c.get("opener") or (lambda *_a: ""))(kind, key)


def negative_editor_href(slug: str, key: str) -> str:
    """The negative editor on Optimization opened on one search term, the
    same address loop_search.editor_href gives its follow ups."""
    return f"/c/{urllib.parse.quote(slug)}/optimize?negative={urllib.parse.quote(key, safe='')}#terms"


def message_match_href(slug: str, campaign_id: str, ad_group_id: str) -> str:
    """Message Match on Optimization with one ad group's ads loaded and
    selected (static/message-match.js reads mm_campaign and mm_group);
    queueing the reviews stays a person's click."""
    q = urllib.parse.urlencode([(k, v) for k, v in (("mm_campaign", campaign_id), ("mm_group", ad_group_id)) if v])
    return f"/c/{urllib.parse.quote(slug)}/optimize" + (f"?{q}" if q else "") + "#message-lab"


def _mm_link(c, campaign_id, ad_group_id) -> str:
    return (f"<a href='{e(message_match_href(c['slug'], str(campaign_id or ''), str(ad_group_id or '')), quote=True)}'>"
            "Review in Message Match</a>")


def _entity_loop(c, check, r, ent):
    if is_meta(c):
        # Round 366 (Meta 5 slice A): Meta's own follow up for this finding,
        # opened by the Brain's pass (loop_audit.meta_audit); none before it.
        return _loop_cell(c, "meta_audit", f"{r['id']}:{ent.get('key')}")
    if c.get("platform") != "gads":
        # Round 178: Message Match, the term editor and follow ups read Google
        # Ads; a Microsoft finding links to none of them yet.
        return ""
    if check.get("follow") == "message_match":
        # Round 141: Google's rating says the ad or its page misses the
        # search; Message Match says where and drafts the change.
        gid = str(ent.get("key") or "")
        return _mm_link(c, ent.get("campaign_id"), gid) if gid else ""
    if check.get("follow") == "search_term":
        # Round 141: the analyser's own follow up for this term when one is
        # open; before the next Brain pass opens it, the editor on the term.
        key = str(ent.get("follow_key") or "")
        if not key:
            return ""
        if ent.get("protected"):
            return (_loop_cell(c, "search_term", key)
                    or f"<a href='{e(_page_url(c, 'terms', v='review'), quote=True)}'>Efficiency review</a>")
        return (_loop_cell(c, "search_term", key)
                or f"<a href='{e(negative_editor_href(c['slug'], key), quote=True)}'>Review the negative</a>")
    if check["loop"] == "setup":
        return _loop_cell(c, "setup", ent.get("loop_key") or "")
    if check["loop"] == "audit" and check["grain"] == "entity":
        return _loop_cell(c, "audit", f"{r['id']}:{ent.get('key')}")
    return ""


def _check_loop(c, check, r):
    if c.get("platform") != "gads":
        return ""
    if check["loop"] == "audit" and check["grain"] == "check":
        return _loop_cell(c, "audit", r["id"])
    return ""


# ------------------------------------------------------------------ the audit page

def _where(c, check) -> str:
    """Where the work for a check is done, as a link."""
    if c.get("platform") != "gads" and check.get("link") not in ("plan", "budgets", "quality"):
        # Round 178: Optimization and Manage are Google's until M2 and M3.
        # Round 281: Microsoft's own plan, Budgets and Quality score pages.
        return ""
    s = urllib.parse.quote(c["slug"])
    k = c.get("key", "")
    link = check.get("link")
    if link == "optimize":
        return f"<a href='/c/{e(s, quote=True)}/optimize#terms'>Open search terms on Optimization</a>"
    if link == "manage":
        return f"<a href='/c/{e(s, quote=True)}/manage?open=searchterms'>Open search terms in Manage</a>"
    if link == "budgets":
        return f"<a href='{e(_page_url(c, 'budgets'), quote=True)}#boost'>Open Budgets</a>"
    if link == "quality":
        return f"<a href='{e(_page_url(c, 'quality'), quote=True)}'>Open Quality score</a>"
    if link == "plan":
        # Round 281: each platform's own plan.
        plat = "msads" if c.get("platform") == "msads" else "gads"
        return (f"<a href='/c/{e(s, quote=True)}/budgets?platform={plat}" + (f"&k={e(k, quote=True)}" if k else "")
                + "'>Open the budget plan</a>")
    return ""


def param_text(spec: dict, v) -> str:
    """A threshold as a person reads it: a share as a percentage."""
    if spec.get("kind") == "share":
        return f"{(_f(v) or 0) * 100:g}%"
    return format(_f(v) or 0, "g")


def _params_form(c, check, r) -> str:
    if not c.get("can_setup") or not check["params"]:
        return ""
    act = f"/c/{urllib.parse.quote(c['slug'])}/ads/{c['platform']}/audit/settings"
    fields = "".join(
        f"<label>{e(spec['label'])}<input name='p_{e(name, quote=True)}' inputmode='decimal' "
        f"value='{e(format(r['params'].get(name, spec['default']), 'g'), quote=True)}' "
        f"aria-describedby='ax-h-{e(check['id'])}-{e(name)}'><small id='ax-h-{e(check['id'])}-{e(name)}'>"
        + (f"A share: 0.1 is 10%. From {spec['min']:g} to {spec['max']:g}." if spec.get("kind") == "share"
           else f"From {spec['min']:g} to {spec['max']:g}.") + "</small></label>"
        for name, spec in check["params"].items())
    return (f"<form method='post' action='{e(act, quote=True)}' class='ax-settings'>"
            f"<input type='hidden' name='t' value='{e(c.get('token', ''), quote=True)}'>"
            f"<input type='hidden' name='check' value='{e(check['id'])}'><input type='hidden' name='do' value='params'>"
            f"<fieldset><legend>Thresholds</legend>{fields}</fieldset>"
            "<button class='btn ghost' type='submit'>Save thresholds</button>"
            "<small>Leave a field empty for the default. The next audit uses them.</small></form>")


def _mute_form(c, check, r) -> str:
    if not c.get("can_setup"):
        return ""
    act = f"/c/{urllib.parse.quote(c['slug'])}/ads/{c['platform']}/audit/settings"
    head = (f"<form method='post' action='{e(act, quote=True)}' class='ax-settings'>"
            f"<input type='hidden' name='t' value='{e(c.get('token', ''), quote=True)}'>"
            f"<input type='hidden' name='check' value='{e(check['id'])}'>")
    m = r.get("muted")
    meta = is_meta(c)
    if m:
        return (head + "<input type='hidden' name='do' value='unmute'>"
                f"<p class='muted'>Muted by {e(m.get('by') or '')} on {e(when(m.get('at')))}: {e(m.get('why') or '')}</p>"
                "<button class='btn ghost' type='submit'>Count this check again</button></form>")
    return (head + "<input type='hidden' name='do' value='mute'>"
            + ("<label>Why mute it<input name='why' maxlength='300' required placeholder='For example: this pixel "
               "is retired'></label>" if meta else
               "<label>Why mute it<input name='why' maxlength='300' required placeholder='For example: search partners "
               "are a test we chose'></label>")
            + "<button class='btn ghost' type='submit'>Mute this check</button>"
            + ("<small>From the next audit, a muted check is still run and shown here, and does not count in the "
               "check score.</small></form>" if meta else
               "<small>From the next audit, a muted check is still run and shown here, and counts in neither "
               "score.</small></form>"))


def _entity_table(c, check, r) -> str:
    ents = r.get("entities") or []
    if not ents:
        return ""
    cur = c.get("currency", "")
    camps = {x["id"]: x.get("name") for x in (((c.get("run") or {}).get("views") or {}).get("campaigns") or [])}
    serious = r["severity"] in ("critical", "error")
    has_lever = any(x.get("lever") or x.get("upside") for x in ents)
    has_loop = any(_entity_loop(c, check, r, x) for x in ents)
    has_camp = any(camps.get(x.get("campaign_id")) and camps.get(x.get("campaign_id")) != x.get("name") for x in ents)
    head = ("<tr><th scope='col'>Name</th>" + ("<th scope='col'>Campaign</th>" if has_camp else "")
            + "<th scope='col'>What the audit saw</th>"
            + ("<th scope='col'>What moves it</th>" if has_lever else "")
            + f"<th scope='col' class='num'>{'Spend, 7 days' if is_meta(c) else 'Spend it touches' if serious else 'Spend, 30 days'}</th>"
            + (f"<th scope='col'>{'Next step' if check.get('follow') == 'message_match' else 'Follow up'}</th>"
               if has_loop else "") + "</tr>")
    rows = ""
    for x in ents:
        sev = x.get("severity") or r["severity"]
        rows += (f"<tr class='ax-e-{e(sev)}'><th scope='row'>{sev_icon(sev) if sev != r['severity'] else ''}"
                 f"{e(x.get('name') or '')}</th>"
                 + (f"<td>{e(camps.get(x.get('campaign_id')) or '')}</td>" if has_camp else "")
                 + f"<td>{e(x.get('evidence') or '')}{counting_cell(c, x) if r['id'] == 'T03' else ''}</td>"
                 + (f"<td>{e(x.get('lever') or '')}" + (f"<br><span class='ax-upside'>{e(x['upside'])}</span>"
                                                       if x.get('upside') else '') + "</td>" if has_lever else "")
                 + f"<td class='num'>{e(money(x.get('spend'), cur)) if x.get('spend') else '&ndash;'}</td>"
                 + (f"<td>{_entity_loop(c, check, r, x)}</td>" if has_loop else "") + "</tr>")
    more = ""
    if r.get("truncated") or (r.get("entities_total") or 0) > len(ents):
        more = (f"<p class='muted'>Showing {len(ents)} of {r.get('entities_total') or len(ents)}, the largest by spend. "
                + ("The follow up lists the same ones." if check["grain"] == "check" else "") + "</p>")
    return (f"<div class='ax-tablewrap'><table class='ax-table'><thead>{head}</thead><tbody>{rows}</tbody></table>"
            f"</div>{more}")


COUNTING_WORDS = {"ONCE_PER_EVENT": "every time the event happens", "ONCE_PER_SESSION": "once per session",
                  "MANY_PER_CLICK": "every conversion", "ONE_PER_CLICK": "one per click", "unread": "not read"}


EXPORT_LINE = {
    "GOOGLE_PAID_CHANNELS": "The GA4 property shares only Google paid channels with Google Ads, so this count is "
                            "set in Google Ads (Goals, Conversions, the action, Count).",
    "PAID_AND_ORGANIC_CHANNELS": "The GA4 property shares paid and organic channels with Google Ads; Google says the "
                                 "count of an imported action is then managed in Google Analytics.",
    "NOT_SELECTED_YET": "The GA4 property has not chosen which channels it shares with Google Ads.",
    "unread": "Which channels the GA4 property shares with Google Ads was not read, so where this count is managed "
              "is not known.",
}


def counting_fix_href(slug: str, x: dict) -> str:
    """The Manage approval for a native Google Ads action's count."""
    return (f"/c/{urllib.parse.quote(slug)}/optimize?" + urllib.parse.urlencode(
        {"fix": "counting", "action": x.get("action_id") or "", "name": x.get("name") or ""}) + "#fix")


def counting_cell(c: dict, x: dict) -> str:
    """Round 142 (Codex): T03's three states, each on its own: where the
    setting lives and what it holds, what Google Ads reports, and the
    outcome the client means to count. Then the one fix for where it lives."""
    ads = COUNTING_WORDS.get(x.get("ads_state") or "", x.get("ads_state") or "not read")
    if c.get("platform") == "msads":
        # Round 180 review: a Microsoft goal's count is set in Microsoft Ads
        # by a person; Google's change flow never opens for a Microsoft id.
        return (f"<ul class='ax-states'><li>{e('Setting lives in Microsoft Ads: counts ' + ads + '.')}</li>"
                f"<li>{e('Set Count to Unique for this goal in Microsoft Ads (conversion goals); the next audit reads it.')}"
                "</li></ul>")
    intended = COUNTING_WORDS.get(x.get("intended") or "", "")
    lines = []
    if x.get("managed_in") == "ga4":
        prop, event = x.get("ga4_property") or "", x.get("ga4_event") or ""
        g = x.get("ga4_state") or "unread"
        lines.append(f"Setting lives in GA4 (property {prop or 'not named'}, key event {event or 'not named'}): "
                     + ("counts " + COUNTING_WORDS.get(g, g) + ", read from the property." if g != "unread" else
                        "not read from the property yet."))
        # Round 147 review (TR-10, QA-7): with paid and organic channels the
        # count is managed in Google Analytics, so no line sends the person
        # to Google Ads to change it.
        where = ("it is managed in Google Analytics, so a person reviews it there"
                 if x.get("ga4_export") == "PAID_AND_ORGANIC_CHANNELS" else "a person reviews it there")
        lines.append(f"Google Ads reports it as: {ads}. An imported action's count cannot be changed in Google Ads "
                     f"from here; {where}. Changing GA4 does not confirm one per click.")
        lines.append(EXPORT_LINE.get(x.get("ga4_export") or "unread", EXPORT_LINE["unread"]))
        lines.append(f"Meant to count: {intended}. {GA.ONCE_PER_SESSION_SAYS}")
        fix = ""
        if x.get("review_ads") or x.get("waiting"):
            lines.append("Review the count and attribution settings in Google Ads. Once per session is not once per click; "
                         "a later audit must confirm the intended Google Ads setting. If Google Ads shows this count as "
                         "managed in Analytics, it cannot be changed there; the next audit reads both again.")
            if x.get("ga4_export") == "PAID_AND_ORGANIC_CHANNELS":
                lines[-1] = ("Review this conversion in Google Analytics: Advertising, Conversion management, "
                             "the conversion's menu (three dots), Google Analytics. Select property "
                             + (prop or "shown above") + ". Its conversion Counting method is separate from "
                             "the key event's once per session setting. The next audit must confirm the Ads count.")
                fix = "<a href='https://analytics.google.com/analytics/web/' rel='noopener' target='_blank'>Review conversion settings in Google Analytics</a>"
            else:
                fix = "<a href='https://ads.google.com/aw/conversions' rel='noopener' target='_blank'>Review conversion settings in Google Ads</a>"
        elif c.get("can_setup") and prop and event:
            act = f"/c/{urllib.parse.quote(c['slug'])}/ads/{c['platform']}/audit/counting"
            fix = (f"<form method='get' action='{e(act, quote=True)}' class='ax-inline'>"
                   f"<input type='hidden' name='property' value='{e(prop, quote=True)}'>"
                   f"<input type='hidden' name='event' value='{e(event, quote=True)}'>"
                   f"<button class='btn ghost' type='submit'>Review the change in GA4</button></form>")
        elif GA.screen(prop):
            fix = f"<a href='{e(GA.screen(prop), quote=True)}' rel='noopener' target='_blank'>Open key events in GA4</a>"
    elif x.get("managed_in") == "google_ads_import":
        # Round 142c: an imported action whose property shares only Google
        # paid channels; its count is a Google Ads setting a person changes.
        g = x.get("ga4_state") or "unread"
        lines.append(f"Setting lives in Google Ads for this imported action: counts {ads}. "
                     + EXPORT_LINE["GOOGLE_PAID_CHANNELS"])
        lines.append("GA4 key event " + (x.get("ga4_event") or "not named") + ": "
                     + ("counts " + COUNTING_WORDS.get(g, g) + ", read from the property" if g != "unread" else
                        "not read") + ". It does not decide this count.")
        lines.append(f"Meant to count: {intended}.")
        fix = ("<a href='https://ads.google.com/aw/conversions' rel='noopener' target='_blank'>Set Count to One in "
               "Google Ads</a>")
    else:
        lines.append(f"Setting lives in Google Ads: counts {ads}.")
        lines.append(f"Meant to count: {intended}.")
        fix = (f"<a href='{e(counting_fix_href(c['slug'], x), quote=True)}'>Count it once per click</a>"
               if x.get("action_id") else "")
    return ("<ul class='ax-states'>" + "".join(f"<li>{e(l)}</li>" for l in lines) + "</ul>" + fix)


def detail(c: dict, r: dict, *, open_: bool = False) -> str:
    check = check_of(c, r["id"])
    plat = c.get("platform") or "gads"
    cur = c.get("currency", "")
    run = c.get("run") or {}
    kick = " &middot; ".join((e(CAT_LABEL.get(r["cat"], r["cat"])), e(AA.SOURCES.get(check["source"], "")),
                              e("Muted" if r.get("muted") else SEV_LABEL.get(r["severity"], "")
                                if r["status"] == "alert" else {"pass": "Passed", "data_needed": "Could not run",
                                                                "not_applicable": "Does not apply"}.get(r["status"], ""))))
    money_line = ""
    if is_meta(c):
        pass   # Round 358: Meta's audit has no money score, so no money line.
    elif r["status"] == "alert" and r.get("measurement") and not r.get("muted"):
        total = (run.get("scores") or {}).get("money", {}).get("total")
        money_line = (f"<p class='ax-money'>Spend measured through this finding: <b>{e(money(r.get('dollars'), cur))}"
                      f"</b> of {e(money(total, cur))} over the last 30 days. Not an estimate of loss: it says how far "
                      f"the reported results can be trusted, and it is kept out of the money score.</p>")
    elif r["status"] == "alert" and r["severity"] in ("critical", "error") and not r.get("muted"):
        total = (run.get("scores") or {}).get("money", {}).get("total")
        money_line = (f"<p class='ax-money'>Spend this finding touches: <b>{e(money(r.get('dollars'), cur))}</b> of "
                      f"{e(money(total, cur))} over the last 30 days.</p>")
    elif r["status"] == "alert":
        money_line = "<p class='ax-money muted'>A recommendation: upside, not exposure. It does not lower the money score.</p>"
    status_note = ""
    if r.get("note") and (r["status"] in ("data_needed", "not_applicable", "pass") or r["id"] in ("K02", "T03")):
        status_note = f"<p class='muted'>{e(r['note'])}</p>"
    if r["id"] == "K02" and c.get("platform") == "gads":
        status_note += (f"<p><a href='{e(_page_url(c, 'terms'), quote=True)}'>Every search term in the window, the "
                        f"conversion delay and protected words</a></p>")
    loop = _check_loop(c, check, r)
    where = _where(c, check)
    params = r.get("params") or {}
    thresholds = ""
    if params:
        thresholds = ("<p class='muted'>Thresholds this run: " + ", ".join(
            f"{e(check['params'][k]['label'].lower())} {e(param_text(check['params'][k], v))}"
            for k, v in params.items() if k in check["params"]) + ".</p>")
    return (f"<dialog class='ax-dialog' id='ax-d-{e(r['id'])}' aria-labelledby='ax-dt-{e(r['id'])}'"
            f"{' open' if open_ else ''} data-ax-dialog>"
            f"<form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button></form>"
            f"<p class='ax-kick'>{kick}</p><h2 id='ax-dt-{e(r['id'])}'>{e(r['headline'])}</h2>"
            f"{money_line}{status_note}"
            f"<dl class='ax-def'><dt>What was checked</dt><dd>{e(AA.text(check, 'what', plat))}</dd>"
            f"<dt>Why it matters</dt><dd>{e(AA.text(check, 'why', plat))}</dd>"
            f"<dt>What to do</dt><dd>{e(AA.text(check, 'fix', plat))}{(' ' + where) if where else ''}</dd></dl>"
            f"{thresholds}"
            + (f"<div class='ax-loopline'>{loop}</div>" if loop else "")
            + _entity_table(c, check, r)
            + (f"<details class='ax-set'><summary>Settings for this check</summary>{_params_form(c, check, r)}"
               f"{_mute_form(c, check, r)}</details>" if c.get("can_setup") else "")
            + ("<p class='ax-dialog-foot'><a href='" + e(_page_url(c, 'audit'), quote=True) + "'>Back to the audit</a></p>"
               if open_ else "")
            + "</dialog>")


def _row(c: dict, r: dict) -> str:
    check = check_of(c, r["id"])
    cur = c.get("currency", "")
    kind = "muted" if r.get("muted") else r["severity"] if r["status"] == "alert" else \
        "pass" if r["status"] == "pass" else "not_run"
    right = ""
    if r["status"] == "alert" and not r.get("muted"):
        if r.get("measurement") and r.get("dollars"):
            right = f"<span class='ax-row-money ax-row-measure'>{e(money(r['dollars'], cur))} measured</span>"
        elif r["severity"] in ("critical", "error") and r.get("dollars"):
            right = f"<span class='ax-row-money'>{e(money(r['dollars'], cur))} of spend</span>"
        elif r["id"] == "B01":
            n = sum(1 for x in r.get("entities") or [] if x.get("upside"))
            right = f"<span class='ax-row-up'>{n} with a simulated step</span>" if n else ""
    loop = _check_loop(c, check, r)
    if not loop and r["status"] == "alert":
        opened = [x for x in (r.get("entities") or []) if _entity_loop(c, check, r, x)]
        if opened:
            loop = f"<span class='ax-row-loops'>{len(opened)} follow up{'s' if len(opened) != 1 else ''}</span>"
    title = r["headline"] if r["status"] == "alert" else r["title"]
    href = _page_url(c, "audit", sev=c.get("sev") or None, open=r["id"]) + f"#check-{r['id']}"
    note = ""
    if r["status"] in ("data_needed", "not_applicable") and r.get("note"):
        note = f"<span class='ax-row-note'>{e(r['note'])}</span>"
    if r.get("muted"):
        note = f"<span class='ax-row-note'>Muted: {e((r['muted'] or {}).get('why') or '')}</span>"
    return (f"<li class='ax-row ax-k-{e(kind)}' id='check-{e(r['id'])}' data-ax-check='{e(r['id'])}' "
            f"data-ax-sev='{e(kind)}'>{sev_icon(kind)}"
            f"<a class='ax-row-title' href='{e(href, quote=True)}' data-ax-open='ax-d-{e(r['id'])}'>{e(title)}</a>"
            f"{note}<span class='ax-row-side'>{right}{loop}"
            f"<span class='ax-row-src'>{e(AA.SOURCES.get(check['source'], ''))}</span></span></li>")


def _changes(c, run) -> str:
    ch = run.get("changes") or {}
    fixed, new = ch.get("fixed") or [], ch.get("new") or []
    if not (fixed or new) or not ch.get("since"):
        return ""
    cur = c.get("currency", "")
    items = "".join(f"<li class='ax-fixed'>{sev_icon('pass')}<b>Fixed:</b> {e(x.get('was') or x['title'])}"
                    + (f" (it touched {e(money(x['dollars'], cur))})" if x.get("dollars") else "") + "</li>"
                    for x in fixed)
    items += "".join(f"<li class='ax-new'>{sev_icon(x.get('severity') or 'recommendation')}<b>New:</b> {e(x['title'])}</li>"
                     for x in new)
    return (f"<section class='card ax-changes'><h2>Since the audit of {e(when(ch['since']))}</h2>"
            f"<ul class='ax-changelist'>{items}</ul><p class='muted'>Fixed means the check passes on this audit's "
            "reads; nobody marked it.</p></section>")


def _pc(v) -> str:
    return "&ndash;" if v is None else f"{e(str(v))}%"


def _history(c, run) -> str:
    hist = [h for h in run.get("history") or [] if h.get("at")]
    if is_meta(c):
        return _history_meta(hist)
    if len(hist) < 2:
        return ("<dialog class='ax-dialog' id='ax-history' aria-labelledby='ax-history-t' data-ax-dialog>"
                "<form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button></form>"
                "<h2 id='ax-history-t'>Score history</h2><p class='muted'>The history starts with this audit; the "
                "next daily audit adds the second point.</p></dialog>")
    W, H, L, R, T, B = 560, 180, 40, 12, 12, 26
    n = len(hist)

    def x(i):
        return L + i * (W - L - R) / (n - 1)

    def y(v):
        return T + (1 - (v or 0) / 100) * (H - T - B)
    lines, points = "", []
    for key, cls in (("check", "ax-l1"), ("money", "ax-l2")):
        d = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f} {y(h.get(key)):.1f}" for i, h in enumerate(hist)
                     if h.get(key) is not None)
        lines += f"<path d='{d}' class='{cls}'/>" if d else ""
    for i, h in enumerate(hist):
        points.append({"x": x(i), "y": y(h.get("check")) if h.get("check") is not None else None,
                       "day": when(h["at"]),
                       "value": f"check {h.get('check') if h.get('check') is not None else 'unknown'}%, money "
                                f"{h.get('money') if h.get('money') is not None else 'unknown'}%"})
    grid = "".join(f"<path d='M{L} {y(v):.1f}H{W - R}' class='ax-grid'/><text x='{L - 6}' y='{y(v) + 4:.1f}' "
                   f"class='ax-ax' text-anchor='end'>{v}%</text>" for v in (0, 50, 100))
    hover = WS.chart_hover(points, top=T, bottom=H - B, label="Scores")
    rows = "".join(f"<tr><td>{e(when(h['at']))}</td><td class='num'>{_pc(h.get('check'))}</td>"
                   f"<td class='num'>{_pc(h.get('money'))}</td><td class='num'>{int(h.get('critical') or 0)}</td>"
                   f"<td class='num'>{int(h.get('error') or 0)}</td></tr>" for h in reversed(hist[-12:]))
    return ("<dialog class='ax-dialog' id='ax-history' aria-labelledby='ax-history-t' data-ax-dialog>"
            "<form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button></form>"
            "<h2 id='ax-history-t'>Score history</h2>"
            f"<svg class='ax-chart' viewBox='0 0 {W} {H}' role='img' aria-label='Check score and money score by audit'"
            f"{hover}>{grid}{lines}</svg>"
            "<p class='ax-legend'><span class='ax-k1'>Check score</span><span class='ax-k2'>Money score</span></p>"
            "<div class='ax-tablewrap'><table class='ax-table'><thead><tr><th>Audit</th><th class='num'>Check</th>"
            "<th class='num'>Money</th><th class='num'>Critical</th><th class='num'>Errors</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div></dialog>")


def _history_meta(hist: list) -> str:
    """Round 358: Meta's score history, the check score only (no money score)."""
    shell = ("<dialog class='ax-dialog' id='ax-history' aria-labelledby='ax-history-t' data-ax-dialog>"
             "<form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button></form>"
             "<h2 id='ax-history-t'>Score history</h2>")
    if len(hist) < 2:
        return shell + ("<p class='muted'>The history starts with this audit; the next audit adds the second "
                        "point.</p></dialog>")
    W, H, L, R, T, B = 560, 180, 40, 12, 12, 26
    n = len(hist)

    def x(i):
        return L + i * (W - L - R) / (n - 1)

    def y(v):
        return T + (1 - (v or 0) / 100) * (H - T - B)
    d = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f} {y(h.get('check')):.1f}" for i, h in enumerate(hist)
                 if h.get("check") is not None)
    lines = f"<path d='{d}' class='ax-l1'/>" if d else ""
    points = [{"x": x(i), "y": y(h.get("check")) if h.get("check") is not None else None, "day": when(h["at"]),
               "value": f"check {h.get('check') if h.get('check') is not None else 'unknown'}%"}
              for i, h in enumerate(hist)]
    grid = "".join(f"<path d='M{L} {y(v):.1f}H{W - R}' class='ax-grid'/><text x='{L - 6}' y='{y(v) + 4:.1f}' "
                   f"class='ax-ax' text-anchor='end'>{v}%</text>" for v in (0, 50, 100))
    hover = WS.chart_hover(points, top=T, bottom=H - B, label="Scores")

    def pc(v):
        return "&ndash;" if v is None else f"{e(str(v))}%"
    rows = "".join(f"<tr><td>{e(when(h['at']))}</td><td class='num'>{pc(h.get('check'))}</td>"
                   f"<td class='num'>{int(h.get('critical') or 0)}</td><td class='num'>{int(h.get('error') or 0)}</td>"
                   "</tr>" for h in reversed(hist[-12:]))
    return (shell + f"<svg class='ax-chart' viewBox='0 0 {W} {H}' role='img' aria-label='Check score by audit'"
            f"{hover}>{grid}{lines}</svg><p class='ax-legend'><span class='ax-k1'>Check score</span></p>"
            "<div class='ax-tablewrap'><table class='ax-table'><thead><tr><th>Audit</th><th class='num'>Check</th>"
            "<th class='num'>Critical</th><th class='num'>Errors</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div></dialog>")


FILTERS = (("alerts", "Needs work"), ("critical", "Critical"), ("error", "Errors"), ("recommendation", "Recommendations"),
           ("passed", "Passed"), ("all", "Every check"))


def _matches(r, sev):
    if sev == "all":
        return True
    if r.get("muted"):
        return False
    if sev == "passed":
        return r["status"] == "pass"
    if sev == "alerts":
        return r["status"] == "alert"
    return r["status"] == "alert" and r["severity"] == sev


def audit_body(c: dict) -> str:
    run = c.get("run") or {}
    if not c.get("connected"):
        return not_connected(c)
    if not run.get("results"):
        return run_line(c, run) + never_run(c)
    cur = c.get("currency", "")
    sev = c.get("sev") if c.get("sev") in dict(FILTERS) else "alerts"
    counts = run.get("counts") or {}
    tabs = ""
    for key, label in FILTERS:
        n = {"alerts": counts.get("critical", 0) + counts.get("error", 0) + counts.get("recommendation", 0),
             "critical": counts.get("critical", 0), "error": counts.get("error", 0),
             "recommendation": counts.get("recommendation", 0), "passed": counts.get("passed", 0),
             "all": len(run.get("results") or [])}[key]
        on = key == sev
        tabs += (f"<a class='ax-sev ax-sev-{key}{' on' if on else ''}' href='{e(_page_url(c, 'audit', sev=key if key != 'alerts' else None), quote=True)}'"
                 + (" aria-current='page'" if on else "") + f">{e(label)} <b>{n}</b></a>")
    results = [r for r in run.get("results") or [] if _matches(r, sev)]
    order = {k: i for i, (k, _l) in enumerate(categories(c))}
    listing = ""
    for cat, label in categories(c):
        rows = [r for r in results if r["cat"] == cat]
        if not rows:
            continue
        rows.sort(key=lambda r: (0 if r["status"] == "alert" else 1, AA.SEV_RANK.get(r["severity"], 9),
                                 -(r.get("dollars") or 0), r["id"]))
        listing += (f"<section class='ax-cat' data-ax-cat='{e(cat)}'><h2>{e(label)}</h2>"
                    f"<ul class='ax-rows'>{''.join(_row(c, r) for r in rows)}</ul></section>")
    if not listing:
        listing = ("<p class='card muted'>Nothing here on this audit." + (" Every check that ran passed."
                                                                       if sev == "alerts" else "")
                   + "</p>")
    rest = ""
    if sev == "alerts":
        others = [r for r in run.get("results") or [] if r["status"] in ("data_needed", "not_applicable") and not r.get("muted")]
        muted = [r for r in run.get("results") or [] if r.get("muted")]
        passed = [r for r in run.get("results") or [] if r["status"] == "pass" and not r.get("muted")]
        for items, label in ((passed, "Passed"), (others, "Could not run or does not apply"), (muted, "Muted")):
            if items:
                items = sorted(items, key=lambda r: (order.get(r["cat"], 9), r["id"]))
                rest += (f"<details class='ax-more'><summary>{e(label)} <b>{len(items)}</b></summary>"
                         f"<ul class='ax-rows'>{''.join(_row(c, r) for r in items)}</ul></details>")
    dialogs = "".join(detail(c, r, open_=(r["id"] == c.get("open"))) for r in run.get("results") or [])
    head_cards = (f"<section class='ax-summary'>{score_card('check', run, cur)}"
                  + ("" if is_meta(c) else score_card("money", run, cur))
                  + (score_card("measurement", run, cur) if (run.get("scores") or {}).get("measurement") else "") +
                  f"<nav class='ax-sevtabs' aria-label='Show checks'>{tabs}</nav></section>")
    return (run_line(c, run) + head_cards + _changes(c, run) + f"<div class='ax-list'>{listing}</div>{rest}"
            + (c.get("follow") or "") + dialogs + _history(c, run))


def audit_actions(c: dict) -> str:
    run = c.get("run") or {}
    hist = ("<button type='button' class='btn ghost' data-ax-show='ax-history'>Score history</button>" if run.get("results") else "")
    return hist + run_form(c)


# ------------------------------------------------------------------ overview

def _tile(label, value, sub="", tone_=""):
    return (f"<div class='tile{(' ' + tone_) if tone_ else ''}'><div class='t-label'>{e(label)}</div>"
            f"<div class='t-value'>{value}</div><div class='t-sub'>{sub}</div></div>")


def _delta(cur_v, prev_v, better="higher"):
    a, b = _f(cur_v), _f(prev_v)
    if a is None or b in (None, 0):
        return "<span class='muted'>no prior period to compare</span>"
    d = (a / b - 1) * 100
    good = (d >= 0) == (better == "higher")
    arrow = "&#9650;" if d >= 0 else "&#9660;"
    cls = "ax-up" if good else "ax-down"
    if better == "neutral":
        cls = "muted"
    return f"<span class='ax-d {cls}'>{arrow} {abs(d):.0f}% vs the 30 days before</span>"


def kpi_tiles(c: dict) -> str:
    k = c.get("kpis")
    cur = c.get("currency", "")
    if k is None:
        return ("<p class='card muted'>The recorded Google Ads rows could not be read just now, so the account's last "
                "30 days are not shown. The audit below is unaffected.</p>")
    # Round 140b: numbers before arithmetic, whatever the reader handed over.
    now = {n: _f(v) for n, v in (k.get("now") or {}).items()}
    prev = {n: _f(v) for n, v in (k.get("prev") or {}).items()}
    if not k.get("now"):
        return (f"<p class='card muted'>No Google Ads rows are recorded for {e(k.get('start', ''))} to "
                f"{e(k.get('end', ''))}. The audit below reads the account itself.</p>")
    cpa_n = (now["cost"] / now["conv"]) if now.get("conv") and now.get("cost") is not None else None
    cpa_p = (prev["cost"] / prev["conv"]) if prev.get("conv") and prev.get("cost") is not None else None
    roas = (now["value"] / now["cost"]) if now.get("cost") and now.get("value") else None
    ctr = (now["clk"] / now["imp"]) if now.get("imp") and now.get("clk") is not None else None
    tiles = (_tile("Spend", e(money(now.get("cost"), cur)), _delta(now.get("cost"), prev.get("cost"), "neutral"))
             + _tile("Conversions", e(f"{_f(now.get('conv')) or 0:,.1f}"), _delta(now.get("conv"), prev.get("conv")))
             + _tile("Cost per conversion", e(money(cpa_n, cur)), _delta(cpa_n, cpa_p, "lower"))
             # Round 418 (section 8 round 5): a Leads client has no conversion value
             # or return on spend tile; Revenue and never chosen are unchanged.
             + ("" if c.get("leads") else
                _tile("Conversion value", e(money(now.get("value"), cur)),
                      f"<span class='muted'>{'ROAS ' + format(roas, '.2f') if roas else 'no value recorded'}</span>"))
             + _tile("Clicks", e(whole(now.get("clk"))), f"<span class='muted'>{pct(ctr, 1)} click through rate</span>")
             + _tile("Impressions", e(whole(now.get("imp"))), _delta(now.get("imp"), prev.get("imp")))
             + _tile("All conversions", e(f"{_f(now.get('allc')) or 0:,.1f}"),
                     "<span class='muted'>every action, primary or not</span>"))
    return (f"<p class='ax-kicker'>Recorded rows, {e(k.get('start', ''))} to {e(k.get('end', ''))}, against the 30 "
            f"days before</p><div class='tiles ax-tiles'>{tiles}</div>")


def overview_body(c: dict) -> str:
    if not c.get("connected"):
        return not_connected(c)
    run = c.get("run") or {}
    cur = c.get("currency", "")
    out = kpi_tiles(c) if c["platform"] in ("gads", "msads") else ""
    if not run.get("results"):
        return out + run_line(c, run) + never_run(c)
    counts = run.get("counts") or {}
    top = sorted((r for r in run["results"] if r["status"] == "alert" and not r.get("muted")),
                 key=lambda r: (AA.SEV_RANK.get(r["severity"], 9), -(r.get("dollars") or 0)))[:5]
    audit = (f"<article class='card ax-card'><div class='card-head'><h2>Audit</h2>"
             f"<a href='{e(_page_url(c, 'audit'), quote=True)}'>Open the audit</a></div>"
             f"<div class='ax-duo'>{score_card('check', run, cur)}{score_card('money', run, cur)}</div>"
             f"<p class='ax-counts'><span class='ax-c-critical'>{sev_icon('critical')}{counts.get('critical', 0)} "
             f"critical</span><span class='ax-c-error'>{sev_icon('error')}{counts.get('error', 0)} "
             f"error{'s' if counts.get('error', 0) != 1 else ''}</span><span class='ax-c-recommendation'>"
             f"{sev_icon('recommendation')}{counts.get('recommendation', 0)} recommendation"
             f"{'s' if counts.get('recommendation', 0) != 1 else ''}</span></p>"
             + ("<ul class='ax-rows ax-compact'>" + "".join(_row(c, r) for r in top) + "</ul>" if top else "")
             + f"<p class='muted ax-small'>Checked {e(ago(run.get('checked_at'), c['now']))}.</p></article>")
    views = run.get("views") or {}
    boosts = [x for x in views.get("campaigns") or []
              if any(ent.get("campaign_id") == x["id"] for r in run["results"] if r["id"] == "B01"
                     for ent in r.get("entities") or [])]
    best = next((x for x in boosts if (x.get("boost") or {}).get("recommended")), None)
    plan = c.get("plan") or {}
    acct = plan.get("account") or {}
    mtd = c.get("mtd") or {}
    budget = (f"<article class='card ax-card'><div class='card-head'><h2>Budget</h2>"
              f"<a href='{e(_page_url(c, 'budgets'), quote=True)}'>Open Budgets</a></div>"
              + (f"<p class='ax-big'>{e(money(mtd.get('spend'), cur))}</p><p class='muted'>Spent {e(mtd.get('start', ''))} "
                 f"to {e(mtd.get('end', ''))}, recorded rows</p>" if mtd.get("spend") is not None else
                 "<p class='muted'>This month's spend could not be read just now.</p>")
              + (f"<p>Plan: <b>{e(money(acct.get('amount'), plan.get('currency') or cur))}</b> for "
                 f"{e(acct.get('start', ''))} to {e(acct.get('end', ''))}"
                 + (", the Google Ads account budget" if plan.get("account_source") == "google_ads" else "")
                 + ".</p>" if plan.get("kind") in AA.DATED_PLAN_KINDS   # round 407
                 else "<p class='muted'>No dated budget plan is saved for Google Ads.</p>")
              + (f"<p><b>{len(boosts)}</b> budget boost opportunit{'ies' if len(boosts) != 1 else 'y'}.</p>" if boosts
                 else "<p class='muted'>No campaign is losing impressions to budget while it converts at or under "
                      "the goal.</p>")
              + (f"<p class='ax-upside'>{e(best['name'])}: {e(best['boost']['sentence'])}</p>" if best else "")
              + "</article>")
    rch = views.get("reach") or {}
    if rch.get("state") == "complete":
        reach = (f"<article class='card ax-card'><div class='card-head'><h2>Search reach</h2>"
                 f"<a href='{e(_page_url(c, 'budgets'), quote=True)}#reach'>Campaigns</a></div>"
                 f"<div class='ax-meters'>{_meter('Impression share', rch.get('share'))}"
                 f"{_meter('Lost to budget', rch.get('lost_budget'), bad=True)}"
                 f"{_meter('Lost to rank', rch.get('lost_rank'), bad=True)}"
                 f"{_meter('Top of page share', rch.get('top'))}{_meter('Absolute top share', rch.get('abs_top'))}</div>"
                 + (f"<p>Google estimates {e(whole(rch.get('missed_budget')))} impressions went to competitors because "
                    + (f"the budget ran out and {e(whole(rch.get('missed_rank')))} because of ad rank, of "
                       if rch.get("missed_rank") is not None else
                       "the budget ran out (the loss to ad rank was not read), of ")
                    + f"{e(whole(rch.get('eligible')))} the search campaigns were eligible for.</p>"
                    if rch.get("missed_budget") is not None else
                    f"<p>Of {e(whole(rch.get('eligible')))} impressions the search campaigns were eligible for, "
                    "the loss to budget was not reported, so missed impressions are not estimated.</p>")
                 + "<p class='muted ax-small'>Impressions only. Clicks and conversions from auctions you lost are not "
                 "estimated here: they are not the auctions you won, so multiplying them out would overstate them. "
                 "Budgets has Google's own simulation of what more budget buys."
                 + (" Some campaigns report share as under 10% or over 90%, so these are approximate." if rch.get("censored") else "")
                 + "</p></article>")
    else:
        reach = ("<article class='card ax-card'><h2>Search reach</h2><p class='muted'>No search campaign reported "
                 "impression share in the audit's 30 days.</p></article>")
    ql = views.get("quality") or {}
    if ql.get("weighted") is not None:
        parts = "".join(_meter(label, (ql.get("parts") or {}).get(p, {}).get("BELOW_AVERAGE"), bad=True,
                               prefix="Below average: ") for p, label in AI.PARTS)
        quality = (f"<article class='card ax-card'><div class='card-head'><h2>Quality score</h2>"
                   f"<a href='{e(_page_url(c, 'quality'), quote=True)}'>Open Quality score</a></div>"
                   f"<p class='ax-big'>{ql['weighted']:.1f}<small> / 10</small></p>"
                   f"<p class='muted'>Weighed by impressions, over {int(ql.get('keywords') or 0):,} keywords with a score; "
                   f"{pct(ql.get('low_share'))} of their impressions sit on scores 1 to 4.</p>"
                   f"<div class='ax-meters'>{parts}</div></article>")
    else:
        quality = ("<article class='card ax-card'><h2>Quality score</h2><p class='muted'>No keyword had a quality "
                   "score in the audit's 30 days.</p></article>")
    return (out + run_line(c, run) + _changes(c, run) + f"<div class='ax-cards'>{audit}{budget}{reach}{quality}</div>"
            + (c.get("follow") or ""))


def _meter(label, v, *, bad=False, prefix=""):
    p = _f(v)
    width = max(0.0, min(100.0, (p or 0) * 100))
    return (f"<div class='ax-meter{' ax-meter-bad' if bad else ''}'><span class='ax-meter-l'>{e(prefix + label)}</span>"
            f"<span class='ax-meter-v'>{e(pct(p))}</span><span class='ax-bar' aria-hidden='true'>"
            f"<i style='width:{width:.0f}%'></i></span></div>")


# ------------------------------------------------------------------ budgets

def _boost_chart(b: dict, cur: str) -> str:
    steps = [s for s in b.get("steps") or [] if s.get("extra_conv_30") is not None]
    if not steps:
        return ""
    W, H, L, R, T, B = 560, 200, 52, 14, 14, 30
    xs = [0.0] + [s["extra_daily"] for s in steps]
    ys = [0.0] + [s["extra_conv_30"] for s in steps]
    xmax, ymax = max(xs) or 1, max(ys) or 1

    def x(v):
        return L + (v / xmax) * (W - L - R)

    def y(v):
        return T + (1 - max(0.0, v) / ymax) * (H - T - B)
    d = " ".join(f"{'M' if i == 0 else 'L'}{x(a):.1f} {y(bv):.1f}" for i, (a, bv) in enumerate(zip(xs, ys)))
    rec = b.get("recommended") or {}
    dots = "".join(f"<circle cx='{x(s['extra_daily']):.1f}' cy='{y(s['extra_conv_30']):.1f}' r='{5 if s.get('budget') == rec.get('budget') else 3.5}' "
                   f"class='{'ax-dot-rec' if s.get('budget') == rec.get('budget') else 'ax-dot-in' if s.get('within') else 'ax-dot-out'}'/>"
                   for s in steps)
    grid = "".join(f"<path d='M{L} {y(v):.1f}H{W - R}' class='ax-grid'/><text x='{L - 6}' y='{y(v) + 4:.1f}' "
                   f"class='ax-ax' text-anchor='end'>{v:,.0f}</text>" for v in (0, ymax / 2, ymax))
    ticks = "".join(f"<text x='{x(v):.1f}' y='{H - 10}' class='ax-ax' text-anchor='middle'>+{v:,.0f}</text>"
                    for v in sorted({0.0, xmax / 2, xmax}))
    points = [{"x": x(s["extra_daily"]), "y": y(s["extra_conv_30"]), "day": f"+{s['extra_daily']:,.2f} a day",
               "value": (f"{s['extra_conv_30']:,.1f} more conversions in 30 days"
                         + (f", {money(s['marginal'], cur)} each extra one" if s.get("marginal") else ""))}
              for s in steps]
    hover = WS.chart_hover(points, top=T, bottom=H - B, label="Extra conversions")
    return (f"<svg class='ax-chart' viewBox='0 0 {W} {H}' role='img' aria-label='Extra conversions in 30 days by "
            f"extra daily budget, from Google&apos;s simulation'{hover}>{grid}<path d='{d}' class='ax-l1'/>{dots}{ticks}"
            "</svg><p class='ax-legend'><span class='ax-k1'>Extra conversions in 30 days</span>"
            "<span class='ax-krec'>The step the goal supports</span><span class='ax-kout'>Over the goal</span></p>")


def _boost_dialog(c: dict, row: dict) -> str:
    b = row.get("boost") or {}
    cur = c.get("currency", "")
    goal = row.get("goal") or {}
    won = row.get("won") or {}
    head = (f"<dialog class='ax-dialog ax-wide' id='boost-{e(row['id'])}' aria-labelledby='boost-t-{e(row['id'])}' "
            f"data-ax-dialog><form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button>"
            f"</form><p class='ax-kick'>Budget boost &middot; {e(row.get('bidding_label') or '')}</p>"
            f"<h2 id='boost-t-{e(row['id'])}'>{e(row['name'])}</h2>")
    lever = f"<p>{e((row.get('lever') or {}).get('sentence') or '')}</p>"
    facts = (f"<p class='muted'>Daily budget {e(money(row.get('budget_daily'), cur))}; last 30 days "
             f"{e(money(row.get('cost'), cur))} for {row.get('conversions') or 0:,.1f} conversions at "
             f"{e(money(row.get('cpa'), cur))} each"
             + (f"; {e(goal.get('basis'))} is {e(money(goal.get('cpa'), cur))}" if goal else "") + ".</p>")
    if b.get("state") != "simulated":
        return head + lever + facts + f"<p class='muted'>{e(b.get('why') or '')}</p></dialog>"
    per_won = any(s.get("per_won") for s in b.get("steps") or [])
    rows = ""
    for s in b.get("steps") or []:
        is_rec = s.get("budget") == (b.get("recommended") or {}).get("budget")
        rows += (f"<tr class='{'ax-rec' if is_rec else ''}'><td class='num'>{e(money(s['budget'], cur))}</td>"
                 f"<td class='num'>+{e(money(s['extra_daily'], cur))}</td>"
                 f"<td class='num'>{s['extra_conv_30']:,.1f}</td><td class='num'>{e(money(s['extra_cost_30'], cur))}</td>"
                 f"<td class='num'>{e(money(s.get('marginal'), cur)) if s.get('marginal') else '&ndash;'}</td>"
                 f"<td class='num'>{e(money(s.get('step_marginal'), cur)) if s.get('step_marginal') else '&ndash;'}</td>"
                 + (f"<td class='num'>{e(money(s.get('per_won'), cur)) if s.get('per_won') else '&ndash;'}</td>" if per_won else "")
                 + f"<td>{'The step the goal supports' if is_rec else 'Within the goal' if s.get('within') else 'Over the goal'}</td></tr>")
    table = ("<div class='ax-tablewrap'><table class='ax-table'><thead><tr><th class='num'>Daily budget</th>"
             "<th class='num'>More a day</th><th class='num'>More conversions, 30 days</th>"
             "<th class='num'>More spend, 30 days</th><th class='num'>Each extra conversion</th>"
             "<th class='num'>Each one in this step</th>"
             + ("<th class='num'>Each extra won customer</th>" if per_won else "")
             + f"<th>Against the goal</th></tr></thead><tbody>{rows}</tbody></table></div>")
    crm = ""
    if won.get("rate") is not None and int(won.get("decided") or 0) >= 15:
        crm = (f"<p class='muted'>Won customer cost uses this campaign's won rate in the CRM: {pct(won['rate'])} of "
               f"{int(won['decided'])} decided people acquired {e(won.get('start', ''))} to {e(won.get('end', ''))}.</p>")
    elif won:
        crm = "<p class='muted'>The CRM has too few decided people from this campaign to price a won customer.</p>"
    rec = b.get("recommended")
    apply_ = ""
    if rec and c.get("can_setup"):
        link = (f"/c/{urllib.parse.quote(c['slug'])}/budgets?platform=gads&boost="
                f"{urllib.parse.quote(row['id'])}:{rec['budget']:.2f}" + (f"&k={urllib.parse.quote(c['key'])}" if c.get('key') else ""))
        apply_ = (f"<p><a class='btn' href='{e(link, quote=True)}'>Put {e(money(rec['budget'], cur))} a day in the "
                  "budget plan</a></p><p class='muted ax-small'>It opens the budget plan with this amount filled in "
                  "from tomorrow to the plan's end. Nothing changes in Google Ads until the plan is saved and the "
                  "change is prepared and applied there, with its confirmation.</p>")
    elif rec:
        apply_ = "<p class='muted'>Changing the budget plan needs Manager access or higher on this client.</p>"
    notes = (f"<p class='muted ax-small'>Google's budget simulation for {e(b.get('start') or '')} to {e(b.get('end') or '')}, "
             "scaled to 30 days. It models the auctions Google saw in those days; it is an estimate, not a promise, "
             "and the measured result after a change is what counts.</p>")
    return (head + f"<p class='ax-upside'>{e(b.get('sentence') or '')}</p>" + lever + facts
            + _boost_chart(b, cur) + table + crm + apply_ + notes + "</dialog>")


def budgets_body(c: dict) -> str:
    if not c.get("connected"):
        return not_connected(c)
    run = c.get("run") or {}
    cur = c.get("currency", "")
    pacing = c.get("pacing") or ""
    if not run.get("results"):
        return pacing + run_line(c, run) + never_run(c)
    views = run.get("views") or {}
    camps = views.get("campaigns") or []
    b01 = next((r for r in run["results"] if r["id"] == "B01"), {})
    b02 = next((r for r in run["results"] if r["id"] == "B02"), {})
    boost_ids = [x.get("campaign_id") for x in b01.get("entities") or []]
    poor_ids = {x.get("campaign_id") for x in b02.get("entities") or []}
    by = {x["id"]: x for x in camps}
    cards, dialogs = "", ""
    for cid in boost_ids:
        x = by.get(cid)
        if not x:
            continue
        b = x.get("boost") or {}
        won = x.get("won") or {}
        goal = x.get("goal") or {}
        facts = [("Bid strategy", e(x.get("bidding_label") or "")),
                 ("Daily budget", e(money(x.get("budget_daily"), cur))),
                 ("Spend, 30 days", e(money(x.get("cost"), cur))),
                 ("Conversions", f"{x.get('conversions') or 0:,.1f}"),
                 ("Cost per conversion", e(money(x.get("cpa"), cur))
                  + (f" <small>goal {e(money(goal.get('cpa'), cur))}</small>" if goal else "")),
                 ("Lost to budget", e(pct(x.get("lost_budget"))) if x.get("lost_budget") is not None
                  else "<small>limited, by Google's status</small>"),
                 ("Lost to rank", e(pct(x.get("lost_rank")))),
                 ("Won rate, CRM", e(pct(won.get("rate"))) if won.get("rate") is not None
                  and int(won.get("decided") or 0) >= 15 else "<small>not enough decided</small>" if won else
                  "<small>no CRM read</small>")]
        dl = "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in facts)
        sim = (f"<p class='ax-upside'>{e(b.get('sentence') or '')}</p>" if b.get("state") in ("simulated", "suggested")
               else f"<p class='muted'>{e(b.get('why') or 'No simulation from Google.')}</p>")
        cards += (f"<article class='ax-boost' id='boost-row-{e(cid)}'><div class='ax-boost-head'><h3>{e(x['name'])}</h3>"
                  f"<span class='ax-boost-act'>{c.get('pace_opener', lambda _c: '')(cid)}"
                  + (f"<a class='btn' href='#boost-{e(cid)}' data-ax-open='boost-{e(cid)}'>Review the steps</a>"
                     if c["platform"] == "gads" else "") + "</span></div>"
                  f"<dl class='ax-facts'>{dl}</dl>{sim}"
                  f"<p class='ax-lever'>{e((x.get('lever') or {}).get('sentence') or '')}</p></article>")
        if c["platform"] == "gads":
            dialogs += _boost_dialog(c, x)
    boost = ("<section class='card ax-section' id='boost'><div class='card-head'><h2>Budget boost opportunities</h2>"
             f"<span class='muted'>From the audit of {e(when(run.get('checked_at')))}</span></div>"
             "<p class='muted'>Campaigns losing impressions to budget while they convert at or under the goal. Each is "
             "judged by what its extra conversions would cost in Google's own budget simulation, not by its average "
             "cost per conversion.</p>"
             + (f"<div class='ax-boosts'>{cards}</div>" if cards else "<p>No campaign qualifies on this audit.</p>")
             + "</section>")
    lines = ""
    for x in camps:
        if x.get("channel") not in ("SEARCH", "PERFORMANCE_MAX") and x.get("lost_budget") is None:
            continue
        flag = ("<span class='ax-pill ax-pill-up'>Boost</span>" if x["id"] in boost_ids else
                "<span class='ax-pill ax-pill-bad'>Fix before budget</span>" if x["id"] in poor_ids else "")
        m = x.get("missed") or {}
        lines += (f"<tr class='ax-main-row'><th scope='row'>{e(x['name'])} {flag}<small>{e(x.get('bidding_label') or '')}"
                  f"</small></th><td class='num'>{e(money(x.get('budget_daily'), cur))}</td>"
                  f"<td class='num'>{e(money(x.get('cost'), cur))}</td>"
                  f"<td class='num'>{e(pct(x.get('is_share')))}</td><td class='num'>{e(pct(x.get('lost_budget')))}</td>"
                  f"<td class='num'>{e(pct(x.get('lost_rank')))}</td>"
                  f"<td class='num'>{e(whole(m.get('lost_budget'))) if m else '&ndash;'}</td>"
                  f"<td class='num'>{e(whole(m.get('lost_rank'))) if m else '&ndash;'}</td></tr>"
                  f"<tr class='ax-sub-row'><td colspan='8'>{e((x.get('lever') or {}).get('sentence') or '')}</td></tr>")
    reach = ("<section class='card ax-section' id='reach'><div class='card-head'><h2>What limits each campaign</h2></div>"
             "<p class='muted'>Impressions missed are Google's own estimate of the auctions each campaign was eligible "
             "for and did not win. Under each campaign, the lever its bid strategy leaves a person.</p>"
             + (f"<div class='ax-tablewrap'><table class='ax-table ax-limits'><thead><tr><th>Campaign</th>"
                "<th class='num'>Daily budget</th><th class='num'>Spend, 30 days</th><th class='num'>Impression share</th>"
                "<th class='num'>Lost to budget</th><th class='num'>Lost to rank</th>"
                "<th class='num'>Missed to budget</th><th class='num'>Missed to rank</th>"
                f"</tr></thead><tbody>{lines}</tbody></table></div>" if lines else
                "<p class='muted'>No campaign reported impression share.</p>")
             + "</section>")
    return pacing + run_line(c, run) + boost + reach + dialogs


# ------------------------------------------------------------------ quality score

def _qs_bars(hist: list) -> str:
    rows = [h for h in hist or [] if h.get("impressions") is not None]
    top = max([h["impressions"] for h in rows] or [0]) or 1
    W, H, L, B, T = 360, 150, 6, 24, 8
    bw = (W - L * 2) / 10
    bars = ""
    for h in rows:
        i = h["qs"] - 1
        hh = (h["impressions"] / top) * (H - T - B)
        cls = "ax-qb-low" if h["qs"] <= 4 else "ax-qb-mid" if h["qs"] <= 6 else "ax-qb-high"
        bars += (f"<rect x='{L + i * bw + 3:.1f}' y='{H - B - hh:.1f}' width='{bw - 6:.1f}' height='{max(hh, 0):.1f}' "
                 f"rx='3' class='{cls}'><title>Score {h['qs']}: {h['impressions']:,} impressions, {h['keywords']} "
                 f"keyword{'s' if h['keywords'] != 1 else ''}</title></rect>"
                 f"<text x='{L + i * bw + bw / 2:.1f}' y='{H - 8}' class='ax-ax' text-anchor='middle'>{h['qs']}</text>")
    return (f"<svg class='ax-chart ax-bars' viewBox='0 0 {W} {H}' role='img' aria-label='Impressions by quality score, 1 to 10'>"
            f"{bars}</svg><p class='ax-legend'><span class='ax-kl'>1 to 4</span><span class='ax-km'>5 and 6</span>"
            "<span class='ax-kh'>7 to 10</span></p>")


def _qs_line(series: list) -> str:
    pts = [s for s in series or [] if s.get("weighted") is not None]
    if len(pts) < 2:
        return "<p class='muted'>Fewer than two weeks of history.</p>"
    W, H, L, R, T, B = 560, 190, 40, 14, 14, 30
    lo = max(1.0, math.floor(min(p["weighted"] for p in pts)) - 1)
    hi = min(10.0, math.ceil(max(p["weighted"] for p in pts)) + 1)
    n = len(pts)

    def x(i):
        return L + i * (W - L - R) / (n - 1)

    def y(v):
        return T + (1 - (v - lo) / ((hi - lo) or 1)) * (H - T - B)
    d = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f} {y(p['weighted']):.1f}" for i, p in enumerate(pts))
    grid = "".join(f"<path d='M{L} {y(v):.1f}H{W - R}' class='ax-grid'/><text x='{L - 6}' y='{y(v) + 4:.1f}' "
                   f"class='ax-ax' text-anchor='end'>{v:.0f}</text>" for v in sorted({lo, (lo + hi) / 2, hi}))
    ticks = "".join(f"<text x='{x(i):.1f}' y='{H - 10}' class='ax-ax' text-anchor='middle'>{e(WS.day_label(pts[i]['week'])[5:])}</text>"
                    for i in sorted({0, n // 2, n - 1}))
    points = [{"x": x(i), "y": y(p["weighted"]), "day": f"Week of {WS.day_label(p['week'])}",
               "value": f"{p['weighted']:.2f} weighed by impressions"} for i, p in enumerate(pts)]
    hover = WS.chart_hover(points, top=T, bottom=H - B, label="Quality score")
    return (f"<svg class='ax-chart' viewBox='0 0 {W} {H}' role='img' aria-label='Quality score by week'{hover}>"
            f"{grid}<path d='{d}' class='ax-l1'/>{ticks}</svg>")


def quality_body(c: dict) -> str:
    if not c.get("connected"):
        return not_connected(c)
    run = c.get("run") or {}
    cur = c.get("currency", "")
    if not run.get("results"):
        return run_line(c, run) + never_run(c)
    ql = (run.get("views") or {}).get("quality") or {}
    if ql.get("state") in (None, "unavailable"):
        return run_line(c, run) + "<p class='card muted'>The keywords could not be read on this audit.</p>"
    if ql.get("weighted") is None:
        return run_line(c, run) + ("<p class='card muted'>No keyword had a quality score in the audit's 30 days. Google "
                                   "reports one only for keywords with enough searches.</p>")
    tiles = (_tile("Quality score, weighed by impressions", f"{ql['weighted']:.1f}", "<span class='muted'>out of 10</span>")
             + _tile("Keywords with a score", f"{int(ql.get('keywords') or 0):,}",
                     f"<span class='muted'>{int(ql.get('unscored') or 0):,} with impressions and no score</span>")
             + _tile("Impressions on scores 1 to 4", e(pct(ql.get("low_share"))),
                     "<span class='muted'>where clicks cost the most</span>")
             + _tile("Impressions without a score", e(pct(ql.get("unscored_share"))),
                     "<span class='muted'>Google reports none for them</span>"))
    parts = ""
    for p, label in AI.PARTS:
        sh = (ql.get("parts") or {}).get(p) or {}
        b, a, g = (sh.get(k) or 0 for k in AI.BANDS)
        parts += (f"<div class='ax-stack'><p class='ax-stack-l'>{e(label)}</p><span class='ax-stackbar' aria-hidden='true'>"
                  f"<i class='ax-s-b' style='width:{b * 100:.0f}%'></i><i class='ax-s-a' style='width:{a * 100:.0f}%'></i>"
                  f"<i class='ax-s-g' style='width:{g * 100:.0f}%'></i></span>"
                  f"<p class='ax-stack-v'>Below average {e(pct(b))} &middot; average {e(pct(a))} &middot; above "
                  f"average {e(pct(g))}</p></div>")
    hist = ql.get("history") or {}
    trend = (_qs_line(hist.get("weeks") or []) if hist.get("state") == "complete"
             else "<p class='muted'>Google's weekly quality score history could not be read on this audit.</p>")
    groups = ""
    for i, g in enumerate(ql.get("ad_groups") or [], 1):
        groups += (f"<tr><td class='num'>{i}</td><th scope='row'>{e(g.get('ad_group') or '')}</th>"
                   f"<td>{e(g.get('campaign') or '')}</td>"
                   f"<td class='num'>{'&ndash;' if g.get('weighted') is None else format(g['weighted'], '.1f')}</td>"
                   f"<td>{e(g.get('worst') or 'none below average')}"
                   + (f" ({e(pct(g.get('worst_share')))} of impressions)" if g.get("worst") else "") + "</td>"
                   f"<td class='num'>{e(money(g.get('cost'), cur))}</td><td class='num'>{g.get('conversions') or 0:,.1f}</td>"
                   + ("<td>" + (_mm_link(c, g.get("campaign_id"), g.get("ad_group_id"))
                                if g.get("worst") in MM_PARTS and g.get("ad_group_id") and c.get("platform") == "gads"
                                else "") + "</td>")
                   + "</tr>")
    camps = "".join(
        f"<tr><th scope='row'>{e(r.get('campaign') or r.get('campaign_id') or '')}</th>"
        f"<td class='num'>{'&ndash;' if r.get('weighted') is None else format(r['weighted'], '.1f')}</td>"
        f"<td class='num'>{r.get('keywords', 0):,}</td>"
        + "".join(f"<td class='num'>{e(pct((r.get('below') or {}).get(p)))}</td>" for p, _l in AI.PARTS) + "</tr>"
        for r in ql.get("campaigns") or [])
    return (run_line(c, run)
            + f"<div class='tiles ax-tiles'>{tiles}</div>"
            + f"<div class='ax-cards'><section class='card ax-card'><h2>The three parts</h2>"
            f"<p class='muted'>Each keyword's rating for each part, weighed by its impressions.</p>{parts}</section>"
            f"<section class='card ax-card'><h2>Impressions by score</h2>{_qs_bars(ql.get('histogram'))}</section></div>"
            f"<section class='card ax-section'><h2>Quality score by week</h2><p class='muted'>Google's historical "
            f"quality score for each week (what it was then, not today's), weighed by that week's impressions.</p>"
            f"{trend}</section>"
            + (f"<section class='card ax-section'><h2>Ad groups to fix first</h2><p class='muted'>Ranked by spend on "
               "scores under 7: where a better score saves the most. The weakest part says what to work on.</p>"
               "<div class='ax-tablewrap'><table class='ax-table'><thead><tr><th class='num'>#</th><th>Ad group</th>"
               "<th>Campaign</th><th class='num'>Score</th><th>Weakest part</th><th class='num'>Spend, 30 days</th>"
               f"<th class='num'>Conversions</th><th>Next step</th></tr></thead><tbody>{groups}</tbody></table></div></section>"
               if groups else "")
            + (f"<section class='card ax-section'><h2>By campaign</h2><div class='ax-tablewrap'><table class='ax-table'>"
               "<thead><tr><th>Campaign</th><th class='num'>Score</th><th class='num'>Keywords</th>"
               + "".join(f"<th class='num'>{e(short)} below average</th>"
                         for short in ("Click rate", "Relevance", "Landing page"))
               + f"</tr></thead><tbody>{camps}</tbody></table></div></section>" if camps else ""))


# ------------------------------------------------------------------ the page

# ------------------------------------------------------------------ round 142: every search term

GROUPS_PER_PAGE = 20
VERDICTS = (("all", "All"), ("review", "Review inefficient spend"), ("watch", "Watch"), ("data", "Data needed"),
            ("none", "Converting or under the line"))


def _settings_form(c, do, fields, button, note="") -> str:
    act = f"/c/{urllib.parse.quote(c['slug'])}/ads/{c['platform']}/audit/settings"
    return (f"<form method='post' action='{e(act, quote=True)}' class='ax-settings'>"
            f"<input type='hidden' name='t' value='{e(c.get('token', ''), quote=True)}'>"
            f"<input type='hidden' name='check' value='K02'><input type='hidden' name='do' value='{e(do)}'>"
            f"<input type='hidden' name='back' value='terms'>{fields}"
            f"<button class='btn ghost' type='submit'>{e(button)}</button>"
            + (f"<small>{e(note)}</small>" if note else "") + "</form>")


def _delay_panel_ms(c: dict) -> str:
    """Round 225: Microsoft reports no conversion lag, so nothing is learned
    and nothing is promoted. The panel says the default in plain words and
    keeps the form for a person's own delay."""
    d = (c.get("terms") or {}).get("delay") or {}
    if d.get("days") is None:
        d = SP.delay_ms(c.get("settings"))
    held = ((c.get("settings") or {}).get("delay") or {})
    days = SP._f(d.get("days"))
    if days is None:   # review R225-5: a stored value that is not a number never breaks the page
        d = SP.delay_ms(None)
        days = SP._f(d.get("days"))
    days = int(days)
    unit = "day" if days == 1 else "days"
    if d.get("default"):
        used = (f"<p><b>{days} {unit}</b>, the Microsoft default.</p>"
                f"<p>Microsoft reports no conversion lag, so the audit waits {days} {unit} before judging a term. "
                f"If this account's conversions land later, set the delay below.</p>")
    else:
        used = (f"<p><b>{days} {unit}</b>, {e(d.get('source') or '')}"
                + (f" ({e(d.get('by') or '')}, {e(when(d.get('at')))})" if d.get("by") else "") + ".</p>"
                f"<p class='muted'>Microsoft reports no conversion lag. Without a delay set here, the audit waits "
                f"{SP.MS_DEFAULT_DELAY} days before judging a term.</p>")
    saved = SP._f(held.get("days"))
    if saved is not None and int(saved) != days:
        used += (f"<p class='muted'>Saved: {int(saved)} day{'' if int(saved) == 1 else 's'}, used from the next "
                 f"audit.</p>")
    form = ""
    if c.get("can_setup"):
        form = _settings_form(
            c, "delay", f"<label>Conversion delay in days<input name='p_days' inputmode='numeric' "
                        f"value='{e(str(held.get('days')) if held.get('days') is not None else '', quote=True)}'>"
                        f"</label><label>Why<input name='why' maxlength='300' placeholder='For example: offline "
                        f"conversions land within ten days'></label>",
            "Save the delay", f"A delay a person sets wins over the {SP.MS_DEFAULT_DELAY} day default. Leave it "
                              f"empty to clear it.")
    return (f"<section class='ax-section ax-delay' aria-labelledby='ax-delay-h'><h2 id='ax-delay-h'>Conversion delay"
            f"</h2>{used}{form}</section>")


def delay_panel(c: dict) -> str:
    """The delay a verdict uses, where it came from, and the learned one
    beside it: shadow until a person promotes it after its backtest."""
    if c.get("platform") == "msads":
        return _delay_panel_ms(c)
    t = c.get("terms") or {}
    d = t.get("delay") or {}
    learned = (c.get("learned") or {}).get("summary") or {}
    promoted = (c.get("learned") or {}).get("promoted") or {}
    held = ((c.get("settings") or {}).get("delay") or {})
    if d.get("days") is not None:
        used = (f"<p><b>{int(d['days'])} days</b>, {e(d.get('source') or '')}"
                + (f" ({e(d.get('by') or '')}, {e(when(d.get('at')))})" if d.get("by") else "") + ".</p>")
    else:
        used = f"<p><b>Not established.</b> {e(d.get('why') or SP.delay(None, None)['why'])}</p>"
    if learned.get("status") == "established":
        late = learned.get("late_share")
        lrn = (f"<p>Learned from this account's own reads: <b>{learned.get('days')} days</b> "
               f"(the 95th percentile of when each day's count stopped changing, weighted by conversions, over "
               f"{learned.get('mature_days')} mature days). Backtest: "
               + (f"{late * 100:.1f}% of those days' conversions arrived after {learned.get('days')} days." if late
                  is not None else "not computed.") + "</p>")
    else:
        lrn = (f"<p>Learned delay: collecting. {e(learned.get('why') or 'No reads kept yet.')} Until it is "
               f"established and a person uses it, it decides nothing.</p>")
    if d.get("save_error"):
        lrn += (f"<p class='ax-stale'>This audit's read of the delay could not be kept ({e(d['save_error'])}), so the "
                f"learned delay did not move. The next audit tries again.</p>")
    if learned.get("lag_p95") is not None:
        lrn += (f"<p class='muted'>Google's own conversion lag split puts 95% of conversions within "
                f"{learned['lag_p95']} days. Google counts that from the impression, not the click, so it is a "
                f"check beside the learned delay, never added to it.</p>")
    if promoted:
        lrn += (f"<p class='muted'>In use since {e(when(promoted.get('at')))}, promoted by {e(promoted.get('by') or '')} "
                f"at {promoted.get('days')} days.</p>")
    forms = ""
    if c.get("can_setup"):
        forms += _settings_form(
            c, "delay", f"<label>Conversion delay in days<input name='p_days' inputmode='numeric' "
                        f"value='{e(str(held.get('days')) if held.get('days') is not None else '', quote=True)}'>"
                        f"</label><label>Why<input name='why' maxlength='300' placeholder='For example: GA4 imports "
                        f"land within three days'></label>",
            "Save the delay", "A delay a person sets wins over the learned one. Leave it empty to clear it.")
        if learned.get("status") == "established" and promoted.get("days") != learned.get("days"):
            act = f"/c/{urllib.parse.quote(c['slug'])}/ads/{c['platform']}/audit/delay/promote"
            forms += (f"<form method='post' action='{e(act, quote=True)}' class='ax-settings'>"
                      f"<input type='hidden' name='t' value='{e(c.get('token', ''), quote=True)}'>"
                      f"<button class='btn' type='submit'>Use the learned delay of {learned.get('days')} days</button>"
                      "<small>After reading its backtest. The next audit judges terms on it.</small></form>")
    return (f"<section class='ax-section ax-delay' aria-labelledby='ax-delay-h'><h2 id='ax-delay-h'>Conversion delay"
            f"</h2>{used}{lrn}{forms}</section>")


def protected_panel(c: dict) -> str:
    words = SP.words(((c.get("settings") or {}).get("protected_words")) or [])
    shown_ = ", ".join(words) if words else "none yet"
    form = ""
    if c.get("can_setup"):
        form = _settings_form(
            c, "protected", f"<label>Protected words, separated by commas<textarea name='p_words' rows='2'>"
                            f"{e(', '.join(words))}</textarea></label>",
            "Save protected words", "A term with one of these words is flagged as fit; the word itself is never "
                                    "offered as a negative.")
    return (f"<section class='ax-section' aria-labelledby='ax-prot-h'><h2 id='ax-prot-h'>Protected words</h2>"
            f"<p>Words that describe what this business sells: <b>{e(shown_)}</b>.</p>{form}</section>")


def _multi_negative_href(slug: str, keys: list) -> str:
    return (f"/c/{urllib.parse.quote(slug)}/optimize?" + urllib.parse.urlencode([("negative", k) for k in keys[:50]])
            + "#terms")


def _verdict_label(r) -> str:
    return {"review": "Review inefficient spend", "watch": "Watch", "data": "Data needed"}.get(r.get("verdict"),
        "Converting" if (_f(r.get("conversions")) or 0) > 0 else "Below review thresholds")


def group_card(c: dict, gid: str, rows: list, words: list) -> str:
    cur = c.get("currency", "")
    name = next((r.get("ad_group") for r in rows if r.get("ad_group")), "") or f"Ad group {gid}"
    spend = sum(_f(r.get("cost")) or 0 for r in rows)
    # Round 225 (review R225-4): on Microsoft an unknown status is never alerted (K02), so never counted.
    open_ = ("NONE",) if c.get("platform") == "msads" else ("NONE", "")
    review = [r for r in rows if r.get("verdict") == "review" and r.get("status") in open_]
    ready = [r for r in review if not r.get("fit")]
    # Round 142c: a div, not a header element: the page header's phone rule
    # (header .muted, one line with an ellipsis) was cutting these lines off.
    head = (f"<div class='ax-group-head'><h3>{e(name)}</h3><p class='muted'>{len(rows):,} term"
            f"{'s' if len(rows) != 1 else ''}, {e(money(spend, cur))}"
            + (f" &middot; {len(review)} to review" if review else "") + "</p>")
    # Round 225: Microsoft's terms page links no negative editor and suggests
    # no phrase negative. Round 282: a term to review gets "Add as negative",
    # one term at a time, when Microsoft changes are on (c["write"]).
    google = c.get("platform") != "msads"
    if ready and google:
        head += (f"<a class='btn ghost' href='{e(_multi_negative_href(c['slug'], [r['follow_key'] for r in ready]), quote=True)}'>"
                 f"Review {len(ready)} as exact negatives</a>")
    if len(ready) < len(review):
        n = len(review) - len(ready)
        head += (f"<p class='muted'>{n} to review {'contains' if n == 1 else 'contain'} a protected word, so "
                 f"{'it is an efficiency review' if n == 1 else 'they are efficiency reviews'}, never a negative.</p>")
    head += "</div>"
    # Round 142b (Codex, remaining 5): the ad group's own keyword totals over
    # the same days, beside the terms and never added to them.
    groups = c.get("groups")
    parent = (groups or {}).get(gid) if isinstance(groups, dict) else None
    if parent:
        pconv = _f(parent.get("conversions")) or 0
        head += (f"<p class='ax-parent muted'>Keywords in this ad group over the same days: "
                 f"{e(money(parent.get('cost'), cur))}, {pconv:g} conversions"
                 + (f", {e(money((_f(parent.get('cost')) or 0) / pconv, cur))} per conversion" if pconv else "")
                 + " (their own totals, never added to the terms).</p>")
    else:
        head += ("<p class='ax-parent muted'>This ad group's keyword totals were not read on this audit, so its "
                 "terms are shown without them.</p>")
    if c.get("matched") not in (None, "complete"):
        head += ("<p class='ax-parent muted'>Which keyword matched each term was not read on this audit"
                 + (" (the read filled its limit)" if c.get("matched") == "capped" else "") + ".</p>")
    unfit = next((r.get("why") for r in rows if r.get("incompatible")), "")
    if unfit:
        head += f"<p class='ax-parent'>{e(unfit)}</p>"
    themes = SP.themes(rows, words)
    th = ""
    if themes:
        items = "".join(
            f"<li><b>{e(t['words'])}</b>: {t['terms']} terms, {e(money(t['spend'], cur))}, "
            + (f"{t['conversions']:g} conversions" if t["conversions"] is not None else "conversions unknown")
            + ("" if not google else " &middot; protected word, never a negative" if t["protected"] else
               " &middot; conversions are unknown, so no phrase negative" if t["conversions"] is None else
               " &middot; converting terms share it, so no phrase negative" if not t["negative_ok"] else
               " &middot; a phrase negative needs its impact read first") + "</li>"
            for t in themes[:5])
        th = f"<details class='ax-themes'><summary>Shared words</summary><ul>{items}</ul></details>"
    body = ""
    for r in sorted(rows, key=lambda r: (["review", "watch", "data", "none"].index(r.get("verdict") or "none"),
                                         -(_f(r.get("cost")) or 0))):
        link = ""
        if not google and r.get("verdict") == "review" and r.get("status") == "NONE":
            # Round 225 (review R225-4): the step in words. Round 282: with
            # Microsoft changes on, "Add as negative" (review R282-T2: built once).
            btn = _ms_negative_button(r, words) if c.get("write") and not r.get("fit") else ""
            if btn and isinstance(c.get("offered"), list):
                c["offered"].append(r.get("term"))
            link = ("<span class='muted'>Efficiency review: check this term's fit before acting</span>" if r.get("fit")
                    else btn or "<span class='muted'>Add it as a negative in Microsoft Ads</span>")
        if google and r.get("verdict") == "review" and r.get("status") in ("NONE", ""):
            # Round 142b: a protected term is an efficiency review, never a
            # negative; its follow up says what to check.
            link = (_loop_cell(c, "search_term", r["follow_key"])
                    or ("<span class='muted'>Efficiency review: its follow up opens on the next Brain pass</span>"
                        if r.get("fit") else
                        f"<a href='{e(negative_editor_href(c['slug'], r['follow_key']), quote=True)}'>Review the negative</a>"))
        fit = (f"<span class='ax-fit'>protected: {e(', '.join(r['fit']))}</span>" if r.get("fit") else "")
        status = {"ADDED": "already a keyword", "EXCLUDED": "already excluded",
                  "ADDED_EXCLUDED": "already a keyword and excluded"}.get(
            r.get("status") or "", "")
        # Round 142c (Codex): the keyword that matched this term, beside it.
        via = ""
        if c.get("matched") == "complete":
            if r.get("keyword"):
                more = int(r.get("keywords") or 0) - 1
                via = (f"<small class='ax-via'>via {e(r['keyword'])} ({e(str(r.get('keyword_match') or '').lower())})"
                       + (f", and {more} more" if more > 0 else "") + "</small>")
            else:
                via = "<small class='ax-via muted'>no matched keyword reported</small>"
        body += (f"<tr data-ax-verdict='{e(r.get('verdict') or 'none')}'><th scope='row'>{e(r['term'])}{fit}"
                 + (f" <small class='muted'>{e(status)}</small>" if status else "") + via + "</th>"
                 f"<td class='num'>{e(money(r.get('cost'), cur))}</td><td class='num'>{whole(r.get('clicks'))}</td>"
                 f"<td class='num'>{'' if r.get('conversions') is None else format(r['conversions'], 'g')}</td>"
                 f"<td class='num'>{'' if r.get('multiple') is None else format(r['multiple'], '.1f') + '&times;'}</td>"
                 f"<td>{e(_verdict_label(r))}</td><td>{link}</td></tr>")
    return (f"<article class='ax-group' data-ax-group='{e(gid)}'>{head}{th}<p class='ax-scroll-help muted'>Swipe across the table for conversions, verdicts and next steps.</p>"
            f"<div class='ax-tablewrap' tabindex='0' role='region' aria-label='Search term metrics for ad group {e(gid, quote=True)}'>"
            f"<table class='ax-table'><thead><tr><th scope='col'>Search term</th><th scope='col' class='num'>Spend</th>"
            f"<th scope='col' class='num'>Clicks</th><th scope='col' class='num'>Conversions</th>"
            f"<th scope='col' class='num'>Of the goal</th><th scope='col'>Verdict</th><th scope='col'>Next step</th>"
            f"</tr></thead><tbody>{body}</tbody></table></div></article>")


def _mm():
    try:
        import msads_manage as MM
    except ImportError:  # pragma: no cover - package layout
        from portal import msads_manage as MM
    return MM


# Microsoft's longest negative keyword (src/write/msads_manage.MAX_NEGATIVE_CHARS).
MS_NEGATIVE_CHARS = 100


def _ms_negative_button(r: dict, words=None) -> str:
    """Round 282 (M2 slice 4): a Microsoft term to review, as a negative on
    its own campaign, through the Manage page's review dialog (round 241).
    Exact by default; the dialog offers Phrase. "" when the term or its
    campaign id would be refused by the server (review R282-S2: a zero id,
    over 100 characters), or when the term holds a protected word saved
    since the audit, so the step stays in words."""
    MM = _mm()
    term, cid = str(r.get("term") or ""), str(r.get("campaign_id") or "")
    if (not term.strip() or len(" ".join(term.split())) > MS_NEGATIVE_CHARS
            or not MM._ID.match(cid) or not cid.strip("0")):   # noqa: SLF001 - the same ASCII digits rule
        return ""
    if words and SP.protected(term, words):
        return ""
    return MM._wbtn("Add as negative", "campaign_negatives", f"Add “{term}” as a negative",  # noqa: SLF001
                    parent=cid, text=term)


def terms_body(c: dict) -> str:
    """Round 142: every paid search term over the mature window, one card per
    ad group, each term's decision record as the audit and the analyser read
    it. Paged by ad group; nothing is cut to a top 25."""
    if not c.get("connected"):
        if c.get("platform") == "msads":
            # Round 225: the Microsoft terms page names no other platform.
            return (f"<section class='card ax-empty'><h2>Microsoft Ads is not connected for {e(c['client_name'])}</h2>"
                    "<p class='muted'>Search terms are shown once an account is connected and audited, because an "
                    "empty account and an unread one are not the same thing.</p>"
                    f"<p><a class='btn' href='/c/{e(c['slug'], quote=True)}?tab=connections'>Open Connections</a></p>"
                    "</section>")
        return not_connected(c)
    t = c.get("terms")
    panels = delay_panel(dict(c, terms=t or {"delay": (c.get("run") or {}).get("delay") or {}})) + protected_panel(c)
    if (not t or t.get("state") != "complete") and c.get("platform") == "msads":
        # Round 225: Microsoft's own reasons (round 224's states).
        first = (t or {}).get("first_day")
        why = {"capped": "Microsoft's search terms read filled its limit, so no term is judged from a part of them.",
               "unavailable": "The search terms read failed on the last audit, so nothing was judged.",
               "not_collected": "Microsoft Ads data for this account "
                                + (f"starts on {first}, after" if first else "does not reach back to")
                                + " the start of the window the audit judges, so no term is judged yet. A short "
                                  "history is never read as zero.",
               "no_window": "The window of mature days could not be set from the delay, so nothing was judged."}.get(
            (t or {}).get("state"), "No audit has read the search terms yet. Run the audit to read them.")
        return run_line(c, c.get("run")) + f"<p class='card'>{e(why)}</p>" + panels
    if not t or t.get("state") != "complete":
        why = {"no_delay": "No terms are judged until the conversion delay is established: set it below, or use the "
                           "learned one once its backtest has run.",
               "capped": "Google's search terms read filled its limit, so no term is judged from a part of them.",
               "unavailable": "The search terms read failed on the last audit, so nothing was judged."}.get(
            (t or {}).get("state"), "No audit has read the search terms yet: the daily pass does, or run it now.")
        return run_line(c, c.get("run")) + f"<p class='card'>{e(why)}</p>" + panels
    cur = c.get("currency", "")
    w = t.get("window") or {}
    recs = t.get("records") or []
    v = c.get("v") if c.get("v") in dict(VERDICTS) else "all"
    counts = t.get("verdicts") or {}
    tabs = "".join(
        f"<a class='ax-sev{' on' if k == v else ''}' href='{e(_page_url(c, 'terms', v=None if k == 'all' else k), quote=True)}'"
        + (" aria-current='page'" if k == v else "") + f">{e(label)} <b>"
        + f"{(t.get('kept') if k == 'all' else counts.get(k, 0)):,}</b></a>" for k, label in VERDICTS)
    shown_ = [r for r in recs if v == "all" or r.get("verdict") == v]
    groups = {}
    for r in shown_:
        groups.setdefault(r["ad_group_id"], []).append(r)
    order = sorted(groups, key=lambda g: (-sum(_f(r.get("cost")) or 0 for r in groups[g]
                                                if r.get("verdict") == "review"),
                                          -sum(_f(r.get("cost")) or 0 for r in groups[g])))
    pages = max(1, math.ceil(len(order) / GROUPS_PER_PAGE))
    pg = min(max(1, int(c.get("p") or 1)), pages)
    words = SP.words(((c.get("settings") or {}).get("protected_words")) or [])
    # Round 282 (review R282-T1): the terms offered on this page, so the
    # dialog and its note come only when a button is shown.
    c = dict(c, groups=t.get("groups"), matched=t.get("matched"), offered=[])
    cards = "".join(group_card(c, g, groups[g], words)
                    for g in order[(pg - 1) * GROUPS_PER_PAGE:pg * GROUPS_PER_PAGE])
    nav = ""
    if pages > 1:
        nav = ("<nav class='ax-pager' aria-label='Ad group pages'>" + "".join(
            f"<a href='{e(_page_url(c, 'terms', v=None if v == 'all' else v, p=i), quote=True)}'"
            + (" aria-current='page' class='on'" if i == pg else "") + f">{i}</a>" for i in range(1, pages + 1))
            + "</nav>")
    policy = t.get("policy") or {}
    head = (f"<section class='ax-section'><p>Every paid search term from <b>{e(w.get('start') or '')}</b> to "
            f"<b>{e(w.get('end') or '')}</b>: {t.get('count', 0):,} terms in {len({r['ad_group_id'] for r in recs}):,} ad "
            f"groups. The window ends {w.get('delay_days')} days before yesterday to allow for delayed conversions. "
            f"More conversions may still arrive; spend after this window is too recent to judge.</p>"
            f"<p class='muted'>Review at {_f(policy.get('review')) or SP.REVIEW:g} times the goal with no conversions, "
            f"watch from {_f(policy.get('watch')) or SP.WATCH:g} times (quiet, never queued). The goal is the "
            f"campaign's target CPA, else the target in the business context; never the account's own cost per "
            f"conversion. Policy {e(policy.get('version') or SP.VERSION)}.</p>"
            + ("<p class='muted'>More terms were read than are kept; the largest by spend are shown.</p>"
               if t.get("capped") else "")
            + (f"<p class='muted'>{t['stale_shards']} part of the list was written by an older audit and is left "
               f"out until the next one.</p>" if t.get("stale_shards") else "")
            + "<details class='ax-method'><summary>How to read no conversions</summary><p>If a term converted "
              "exactly at the goal, the chance it would still show no conversion at 3 times the goal is about "
              f"{SP.zero_chance(3) * 100:.0f}%, at 2 times about {SP.zero_chance(2) * 100:.0f}%. That is a note on "
              "the method under a simple model, not the chance the spend was wasted.</p></details></section>")
    note = write = ""
    if c.get("write") and c.get("platform") == "msads" and c["offered"]:
        # Round 282: the one review dialog and its script, only when a term
        # on this page is offered (Microsoft changes on, a person who may
        # change ad accounts, a term to review).
        note = ("<p class='muted ax-msw-note'>Add as negative adds a term to its own campaign as an exact "
                "negative, or phrase if you pick it. Microsoft checks it first, and nothing is sent until you apply "
                "the reviewed change. The term shows as excluded after the next audit.</p>")
        write = _mm().write_dialog(c["write"])
    return (run_line(c, c.get("run")) + head + f"<nav class='ax-sevtabs' aria-label='Show terms'>{tabs}</nav>"
            + note + (cards or "<p class='card muted'>No term here in this window.</p>") + nav + write + panels)


TITLES = {"overview": "Overview", "audit": "Audit", "budgets": "Budgets", "quality": "Quality score",
          "terms": "Search terms"}


# Round 178: the account pages were written for Google Ads. On Microsoft Ads
# each sentence that names Google, or a Google only tool, says Microsoft's
# own thing instead. Longest first, so a sentence is never half replaced.
MS_SAYS = (
    ("Each is judged by what its extra conversions would cost in Google's own budget simulation, not by its average "
     "cost per conversion.",
     "Each is judged by its cost per conversion against the goal. Microsoft has no budget simulation, so what a "
     "bigger budget would buy is not estimated here."),
    ("Budgets has Google's own simulation of what more budget buys.",
     "Microsoft gives a suggested budget per campaign, not a curve of steps; it comes with the live Microsoft read."),
    ("Google's weekly quality score history could not be read on this audit.",
     "Microsoft's quality score history is not collected yet."),
    ("No simulation from Google.", "Microsoft has no budget simulation."),
    ("Google returned no budget simulation for this campaign. It publishes one only for some campaigns and bid "
     "strategies with enough recent history.",
     "Microsoft has no budget simulation; its suggested budget for this campaign comes with the live Microsoft read."),
    ("No dated budget plan is saved for Google Ads.", "No dated budget plan is saved for Microsoft Ads."),
    ("The recorded Google Ads rows", "The recorded Microsoft Ads rows"),
    ("No Google Ads rows are recorded", "No Microsoft Ads rows are recorded"),
    ("limited, by Google&#x27;s status", "limited, by Microsoft&#x27;s status"),
    ("limited, by Google's status", "limited, by Microsoft's status"),
    ("Impressions missed are Google's own estimate", "Impressions missed are Microsoft's own estimate"),
    ("Google estimates ", "Microsoft estimates "),
    ("keywords Google rarely serves", "keywords Microsoft rarely serves"),
    ("Keywords Google rarely serves", "Keywords Microsoft rarely serves"),
    ("Times the Google search cost per conversion", "Times the cost per conversion on Microsoft's own search sites"),
    ("No keyword had a quality score in the audit's 30 days. Google reports one only",
     "No keyword had a quality score in the audit's 30 days. Microsoft reports one only"),
    ("Google reports none for them", "Microsoft reports none for them"),
    ("Google's historical quality score", "Microsoft's historical quality score"),
)


def say(c: dict, body: str) -> str:
    """The page body in the platform's own words (round 178)."""
    if c.get("platform") != "msads":
        return body
    for google, microsoft in MS_SAYS:
        body = body.replace(google, microsoft)
    return body


def page(c: dict, which: str) -> str:
    """One account page inside the platform's menu."""
    body = say(c, {"overview": overview_body, "audit": audit_body, "budgets": budgets_body, "quality": quality_body,
                   "terms": terms_body}[which](c))
    actions = {"audit": audit_actions}.get(which, lambda _c: run_form(_c))(c)
    if which == "budgets" and c.get("connected") and c["platform"] == "gads":
        k = c.get("key", "")
        actions = (f"<a class='btn ghost' href='/c/{e(urllib.parse.quote(c['slug']), quote=True)}/budgets?platform=gads"
                   + (f"&k={e(k, quote=True)}" if k else "") + "'>Budget plan</a>") + actions
    head = AP.head(c["platform"], TITLES[which], c["client_name"], c.get("account") or "", actions)
    menu = AP.menu(c["platform"], c["slug"], which, key=c.get("key", ""), client=c.get("client"))
    return AP.frame(menu, head + body, platform=c["platform"])


# ------------------------------------------------------------------ the agency grid

COLUMNS = (("check", "Check score"), ("money", "Money score"), ("critical", "Critical"), ("error", "Errors"),
           ("recommendation", "Recommendations"), ("spend30", "Spend, 30 days"), ("mtd", "This month"),
           ("plan", "Plan"), ("projected", "Projected"), ("boost", "Budget boosts"), ("lost_budget", "Lost to budget"),
           ("lost_rank", "Lost to rank"), ("qs", "Quality score"), ("checked", "Last audit"))


def _tipcell(n: int, titles: list, href: str, kind: str) -> str:
    if not n:
        return "<td class='num ax-zero'>0</td>"
    pop = "".join(f"<li>{e(t)}</li>" for t in titles[:8]) + (f"<li>and {len(titles) - 8} more</li>" if len(titles) > 8 else "")
    return (f"<td class='num'><a class='ax-cnt ax-cnt-{kind}' href='{e(href, quote=True)}'>{n}"
            f"<span class='ax-tip-pop' role='tooltip'><ul>{pop}</ul></span></a></td>")


def agency_row(row: dict, now: dt.datetime) -> str:
    run = row.get("run") or {}
    slug = row["slug"]
    # Round 277: the row opens its own platform's pages.
    plat = "msads" if row.get("platform") == "msads" else "gads"
    base = f"/c/{urllib.parse.quote(slug)}/ads/{plat}/audit"
    cur = (run.get("currency") or row.get("currency") or "")
    name = e(row.get("name") or slug)
    acct = e(row.get("account") or "")
    who = (f"<th scope='row' data-col='account'><a href='/c/{e(urllib.parse.quote(slug), quote=True)}/ads/{plat}'>{name}</a>"
           f"<small>{acct}</small></th>")
    if not run.get("results"):
        att = run.get("last_attempt") or {}
        # Round 277 (review R277-1): the daily pass audits Google only, so a
        # Microsoft row says where its audit is run.
        note = ("The last audit could not read the account." if att else
                "No audit yet: run it from its Audit page." if plat == "msads" else
                "No audit yet: the daily pass runs it.")
        return (f"<tr data-ax-client='{e(slug, quote=True)}' data-ax-alerts=''>{who}"
                f"<td colspan='{len(COLUMNS)}' class='muted'>{e(note)}</td></tr>")
    sc, counts = run.get("scores") or {}, run.get("counts") or {}
    alerts = [r for r in run["results"] if r["status"] == "alert" and not r.get("muted")]
    by = {s: [r["headline"] for r in alerts if r["severity"] == s] for s in AA.SEVERITIES}
    views = run.get("views") or {}
    rch, ql = views.get("reach") or {}, views.get("quality") or {}
    b01 = next((r for r in run["results"] if r["id"] == "B01"), {})
    boosts = [x.get("name") for x in b01.get("entities") or []] if b01.get("status") == "alert" else []
    plan, mtd = row.get("plan") or {}, row.get("mtd") or {}
    acct_plan = plan.get("account") or {}
    projected = row.get("projected")
    cells = {
        "check": f"<td data-col='check' class='ax-sc ax-t-{tone(sc.get('check', {}).get('pct'))}'>"
                 f"{_mini(sc.get('check', {}).get('pct'))}</td>",
        "money": f"<td data-col='money' class='ax-sc ax-t-{tone(sc.get('money', {}).get('pct'))}'>"
                 f"{_mini(sc.get('money', {}).get('pct'))}</td>",
        "critical": _tipcell(counts.get("critical", 0), by["critical"], f"{base}?sev=critical", "critical"),
        "error": _tipcell(counts.get("error", 0), by["error"], f"{base}?sev=error", "error"),
        "recommendation": _tipcell(counts.get("recommendation", 0), by["recommendation"], f"{base}?sev=recommendation",
                                   "recommendation"),
        "spend30": f"<td class='num'>{e(money(run.get('spend'), cur))}</td>",
        "mtd": f"<td class='num'>{e(money(mtd.get('spend'), cur)) if mtd.get('spend') is not None else '&ndash;'}</td>",
        "plan": (f"<td class='num'>{e(money(acct_plan.get('amount'), plan.get('currency') or cur))}</td>"
                 if plan.get("kind") in AA.DATED_PLAN_KINDS   # round 407
                 else "<td class='muted'>No plan</td>"),
        "projected": (f"<td class='num ax-p-{e(row.get('pace_tone') or 'muted')}'>{e(money(projected, cur))}</td>"
                      if projected is not None else "<td class='num'>&ndash;</td>"),
        "boost": _tipcell(len(boosts), boosts, f"/c/{urllib.parse.quote(slug)}/ads/{plat}/budgets#boost", "boost"),
        "lost_budget": f"<td class='num'>{e(pct(rch.get('lost_budget')))}</td>",
        "lost_rank": f"<td class='num'>{e(pct(rch.get('lost_rank')))}</td>",
        "qs": f"<td class='num'>{'&ndash;' if ql.get('weighted') is None else format(ql['weighted'], '.1f')}</td>",
        "checked": (f"<td class='{'ax-stale' if stale(run, now) else ''}' title='{e(when(run.get('checked_at')), quote=True)}'>"
                    f"{e(ago(run.get('checked_at'), now))}</td>"),
    }
    ids = " ".join(r["id"] for r in alerts)
    tds = "".join(cells[k].replace("<td", f"<td data-col='{k}'", 1) if "data-col" not in cells[k][:20] else cells[k]
                  for k, _l in COLUMNS)
    return f"<tr data-ax-client='{e(slug, quote=True)}' data-ax-alerts='{e(ids, quote=True)}'>{who}{tds}</tr>"


def _mini(p) -> str:
    v = _f(p)
    if v is None:
        return "&ndash;"
    return f"<span class='ax-mini'><b>{int(v)}%</b><span class='ax-bar' aria-hidden='true'><i style='width:{v:.0f}%'></i></span></span>"


def _grid_href(ctx: dict, platform) -> str:
    """Round 277: the grid's address for a platform, keeping the admin key."""
    q = {}
    if platform == "msads":
        q["p"] = "msads"
    if ctx.get("k"):
        q["k"] = ctx["k"]
    return ctx["base"] + ("?" + urllib.parse.urlencode(q) if q else "")


def _plat_tabs(ctx: dict) -> str:
    """Round 277: Google Ads and Microsoft Ads, each a plain link (no script)."""
    cur = "msads" if ctx.get("platform") == "msads" else "gads"
    out = []
    for plat, label in (("gads", "Google Ads"), ("msads", "Microsoft Ads")):
        if plat == cur:
            out.append(f"<span class='on' aria-current='page'>{label}</span>")
        else:
            out.append(f"<a href='{e(_grid_href(ctx, plat), quote=True)}'>{label}</a>")
    return "<nav class='ax-plat' aria-label='Platform'>" + "".join(out) + "</nav>"


def agency_body(ctx: dict) -> str:
    rows = ctx.get("rows") or []
    now = ctx["now"]
    plat = "msads" if ctx.get("platform") == "msads" else "gads"
    wanted = ctx.get("alert") or ""
    needle = (ctx.get("q") or "").lower()
    shown = [r for r in rows
             if (not needle or needle in str(r.get("name") or "").lower() or needle in r["slug"].lower())
             and (not wanted or any(x["id"] == wanted and x["status"] == "alert" and not x.get("muted")
                                    for x in ((r.get("run") or {}).get("results") or [])))]
    alert_counts = {}
    for r in rows:
        for x in (r.get("run") or {}).get("results") or []:
            if x["status"] == "alert" and not x.get("muted"):
                alert_counts[x["id"]] = alert_counts.get(x["id"], 0) + 1
    opts = "<option value=''>Every account</option>" + "".join(
        f"<option value='{e(ch['id'])}'{' selected' if ch['id'] == wanted else ''}>{e(AA.text(ch, 'title', plat))} "
        f"({alert_counts.get(ch['id'], 0)})</option>"
        for ch in AA.CATALOG if alert_counts.get(ch["id"]) or ch["id"] == wanted)
    head_cells = "<th scope='col' data-col='account'>Account</th>" + "".join(
        f"<th scope='col' data-col='{k}' class='{'num' if k not in ('check', 'money', 'checked') else ''}'>{e(l)}</th>"
        for k, l in COLUMNS)
    body = "".join(agency_row(r, now) for r in shown)
    ms = ctx.get("platform") == "msads"
    plat_name = "Microsoft Ads" if ms else "Google Ads"
    if not rows:
        table = (f"<p class='card muted'>No client here has a {plat_name} account. Connect one on Connections and "
                 + ("it appears here; run its audit from its Audit page.</p>" if ms else
                    "its audit appears here after the next daily pass.</p>"))
    elif not shown:
        table = (f"<p class='card muted'>No account matches. <a href='{e(_grid_href(ctx, ctx.get('platform')), quote=True)}'>"
                 "Show every account</a>.</p>")
    else:
        table = (f"<div class='ax-gridwrap'><table class='ax-grid' data-ax-grid><thead><tr>{head_cells}</tr></thead>"
                 f"<tbody>{body}</tbody></table></div>")
    colbox = "".join(f"<label><input type='checkbox' data-ax-col='{k}' checked> {e(l)}</label>" for k, l in COLUMNS)
    missing = ctx.get("without") or 0
    return (
        "<div class='gx ax-agency'>"
        "<div class='page-head'><div class='page-title'>"
        + ("<span class='g ms' aria-hidden='true'>M</span>" if ms else "<span class='g' aria-hidden='true'>G</span>")
        + "<div>"
        f"<h1>Audit and budget</h1><p>{e(ctx.get('scope_name') or '')} &middot; every client's {plat_name} account"
        "</p></div></div><div class='actions'>"
        + _plat_tabs(ctx) +
        "<button type='button' class='btn ghost' data-ax-show='ax-columns'>Columns</button>"
        "</div></div>"
        f"<form class='ax-filters' method='get' action='{e(ctx['base'], quote=True)}' role='search'>"
        f"<label>Find accounts by alert<select name='alert' data-ax-alert-filter>{opts}</select></label>"
        f"<label>Search<input type='search' name='q' value='{e(ctx.get('q') or '', quote=True)}' maxlength='80' "
        "placeholder='Client name' data-ax-search></label>"
        + (f"<input type='hidden' name='k' value='{e(ctx['k'], quote=True)}'>" if ctx.get("k") else "")
        + ("<input type='hidden' name='p' value='msads'>" if ms else "")
        + "<button class='btn' type='submit'>Apply</button></form>"
        f"<p class='ax-kicker'>{len(shown)} of {len(rows)} account{'s' if len(rows) != 1 else ''}"
        + (f" &middot; {missing} client{'s' if missing != 1 else ''} without a {plat_name} account" if missing else "")
        + ". Scores and counts are each account's latest audit; this month is recorded spend to yesterday.</p>"
        + table
        + "<dialog class='ax-dialog' id='ax-columns' aria-labelledby='ax-columns-t' data-ax-dialog>"
          "<form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button></form>"
          f"<h2 id='ax-columns-t'>Columns</h2><div class='ax-colbox' data-ax-colbox>{colbox}</div>"
          "<p class='muted ax-small'>Kept in this browser.</p></dialog>"
        + "</div>")


def dumps(v) -> str:
    return json.dumps(v, separators=(",", ":"), default=str)
