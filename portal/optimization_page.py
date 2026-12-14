"""Optimization, the v7 interface, rendered from the account's own numbers.

Round 75 (Jefe): "I want you to build this exactly on the optimization tab,
all the options there including the layout ui and ux."

This is Codex's approved v7 layout on the live route: the two tools as tabs,
the search term table with its Why column and its selection, the inline
negative editor above the table, the Message Match panel with its journey and
copy workspace, the business context drawer and the review queue.

One rule decided every departure from the preview. The preview is a design
fixture and every number in it is invented. This page shows what the account
actually returned, and where the product has not run something it says so
rather than filling the space with a plausible sentence. So:

  The recommendation column is the rule the warehouse analysis already
  applies, named as a rule. The model has not read these queries on page load
  and the column does not imply it has.

  The Why column carries the business context fields that a decision would
  rest on, and says that the grounded analysis runs per query on request.
  Twenty four model calls on page load would be a bill and a lie.

  Every count and every figure is the account's. A read that failed says so.
"""
import html as html_mod
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

E = html_mod.escape


def _evidence_rail(context, version, google, google_error, analyses, analyses_error):
    try:
        from .optimization_context import REQUIRED, FIELDS
    except ImportError:
        from optimization_context import REQUIRED, FIELDS
    missing = [FIELDS[k] for k in REQUIRED if not str(context.get(k) or '').strip()]
    ready = bool(version) and not missing
    current = sum(1 for a in analyses or [] if not a.get('stale') and (a.get('result') or {}).get('state') == 'complete')
    stale = sum(1 for a in analyses or [] if a.get('stale'))
    detail = ('Version ' + str(version) + ' ready for analysis' if ready else
              'Complete ' + str(len(missing)) + ' required fields' if missing else 'Save your business context')
    return (
        "<section class='evidence-rail' aria-label='Evidence readiness'>"
        f"<button data-context class='evidence-step'><span class='step-index'>01</span><span>"
        f"<strong>Business context</strong><small>{E(detail)}</small></span><span aria-hidden='true'>&#8599;</span></button>"
        "<div class='evidence-step'><span class='step-index'>02</span><span><strong>Query evidence</strong>"
        f"<small>{'Live account read unavailable' if google_error else str(len(google)) + ' scoped rows returned' if google else 'No scoped rows returned'}</small></span></div>"
        "<div class='evidence-step'><span class='step-index'>03</span><span><strong>Message Match</strong>"
        f"<small>{'Stored results unavailable' if analyses_error else str(current) + ' current · ' + str(stale) + ' need a fresh run'}</small></span></div>"
        "<div class='evidence-step'><span class='step-index'>04</span><span><strong>You decide</strong>"
        "<small>Inspect, edit, validate, approve</small></span></div></section>"
        + ("<p class='readiness-note'>Analysis needs: " + E(', '.join(missing)) + ". Open Business context to finish setup.</p>" if missing else '')
    )


def _money(value, currency):
    # Round 132: a currency not recorded is the plain number, never a guessed code.
    try:
        return f"{currency} {float(value):,.2f}".strip()
    except (TypeError, ValueError):
        return "--"


def _num(value, places=0):
    try:
        return f"{float(value):,.{places}f}"
    except (TypeError, ValueError):
        return "--"


def _decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def _cost_micros(row):
    value = _decimal(row.get('costMicros'))
    if value is not None and value == value.to_integral_value():
        return int(value)
    value = _decimal(row.get('cost'))
    return int((value * 1000000).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if value is not None else None


def summarize_rows(rows):
    """Loaded row grain, independent of recommendations; exact integer micros."""
    out = dict(rows=len(rows), converted=0, zero=0, unknown=0, totalMicros=0,
               zeroMicros=0, convertedMicros=0, unknownMicros=0, missingCost=0, missingZeroCost=0)
    for row in rows:
        conv, cost = _decimal(row.get('conversions')), _cost_micros(row)
        kind = 'unknown' if conv is None else 'converted' if conv > 0 else 'zero'
        out[kind] += 1
        if cost is None:
            out['missingCost'] += 1
            out['missingZeroCost'] += int(kind == 'zero')
        else:
            out['totalMicros'] += cost
            out[kind + 'Micros'] += cost
    return out


def _metric_attrs(row):
    cost, conv = _cost_micros(row), _decimal(row.get('conversions'))
    return f" data-cost-micros='{cost if cost is not None else ''}' data-conversions='{conv if conv is not None else ''}'"


def _summary_markup(rows, currency, kind, unavailable=False, capped=False):
    s = summarize_rows(rows)
    def money(key, missing):
        return '--' if unavailable or s[missing] else f"{currency} {(Decimal(s[key])/1000000).quantize(Decimal('.01'), rounding=ROUND_HALF_UP):,.2f}".strip()
    noun = 'keyword rows' if kind == 'keywords' else 'search term rows'
    count = lambda key: '--' if unavailable else str(s[key])
    return (
        f"<div class='analysis-summary' data-layout-item='{kind}-summary' data-layout-label='{kind.title()} summary' data-layout-description='Counts and spend for the currently filtered rows. Loaded rows may cover only part of the account.' data-analysis-summary='{kind}' data-unavailable='{str(bool(unavailable)).lower()}' data-capped='{str(bool(capped)).lower()}'>"
        "<div class='summary-scope'><span class='eyebrow'>CURRENT TABLE FILTERS</span>"
        f"<span data-summary='scope'>{'Read unavailable' if unavailable else str(s['rows']) + ' loaded ' + noun + (' · PARTIAL SUBTOTAL: read capped' if capped else '')}</span></div>"
        "<div class='terms-summary'>"
        f"<div data-layout-field='{kind}-converted' data-layout-label='Rows with conversions' data-layout-category='Conversions' data-layout-description='Rows with more than zero recorded conversions in the current table filters. This is not the number of conversions and does not prove profitability.'><small>WITH RECORDED CONVERSIONS</small><strong data-summary='converted'>{count('converted')}</strong><span>rows, not a keep verdict</span></div>"
        f"<div data-layout-field='{kind}-zero' data-layout-label='Rows without conversions' data-layout-category='Conversions' data-layout-description='Rows with zero recorded conversions in the current table filters. This does not prove irrelevance; check lag and business fit.'><small>ZERO RECORDED CONVERSIONS</small><strong data-summary='zero'>{count('zero')}</strong><span>rows to investigate</span></div>"
        f"<div data-layout-field='{kind}-zero-spend' data-layout-label='Spend without conversions' data-layout-category='Spend' data-layout-description='Sum of known spend on filtered zero-conversion rows. Observed spend is not an estimate of recoverable savings.'><small>SPEND ON ZERO-CONVERSION ROWS</small><strong data-summary='zeroSpend'>{money('zeroMicros','missingZeroCost')}</strong><span>observed cost, not savings</span></div>"
        f"<div class='summary-total' data-layout-field='{kind}-total-spend' data-layout-label='Total filtered spend' data-layout-category='Spend' data-layout-description='Sum of spend for the currently filtered rows, rounded once from integer micros. Keyword totals come from the independent keyword report; search term rows may be incomplete.'><small>TOTAL {'KEYWORD' if kind == 'keywords' else 'SEARCH TERM'} SPEND</small><strong data-summary='total'>{money('totalMicros','missingCost')}</strong><span>sum of filtered rows</span></div></div>"
        "<p data-summary='selection' class='summary-selection' hidden></p>"
        "<details class='summary-method'><summary>How these numbers are calculated</summary>"
        "<p>Every card follows the table filters and the displayed account date window. Checkboxes select actions; they do not change the cards. "
        + ("A keyword row is one keyword criterion in one ad group. Spend comes from the independent Google keyword report, never from adding its visible search terms. " if kind == 'keywords' else
           "A search term row is one query in one ad group. The same phrase in two groups counts as two rows. Filtering by matched keyword finds linked rows; it retains each row’s full query spend, including other keyword matches. ")
        + "Google may omit search terms. Loaded rows are not a claim of complete account spend; a capped read is a partial subtotal. "
        "Conversion counts may be fractional. Positive conversions do not establish profitability; zero conversions do not establish irrelevance. "
        "Missing values stay unknown. Money is summed in integer micros and rounded once for display. CPA, when shown, is spend divided by conversions, never an average of row CPAs.</p>"
        "<p data-summary='reconcile'>Known spend reconciles across rows with conversions, zero conversions and unknown conversions.</p>"
        "</details></div>")


def _rule(term):
    conv = _decimal(term.get('conversions'))
    if conv is None:
        return 'Review', 'Conversion data unavailable. No performance verdict.'
    if conv > 0:
        return 'Review', 'Recorded conversions. Review business fit and economics.'
    if (_decimal(term.get('cost')) or 0) > 0:
        return 'Review', 'Spend with no recorded conversion in this window.'
    return 'Review', 'No spend recorded in this window.'


def _context_line(context):
    """The context fields a decision about relevance would actually use."""
    order = ("customer", "conversion_goal", "exclusions", "negatives",
             "high_value_keywords")
    held = [(k, str(context.get(k) or "").strip()) for k in order]
    return [(k, v) for k, v in held if v]


def _terms_panel(analysis, terms_error, google, google_error, currency,
                 context, version, capped=False):
    if terms_error and (google is None or google_error):
        return ("<section id='terms' role='tabpanel' aria-labelledby='terms-tab' hidden>"
                "<div class='method'><span>!</span><div>"
                "<strong>The search term read did not answer.</strong>"
                f"<p>{E(terms_error)}. Nothing is shown here rather than a zero. "
                "The recorded data is unchanged; reload to retry.</p>"
                "</div></div></section>")
    # Round 76, from Codex: the warehouse rows carry no ad group, so a query
    # opened from this table could not be analysed and picking the first
    # matching ad group in the account would have been a guess. One query runs
    # in as many ad groups as target it. Google's own search term report
    # carries the campaign and the ad group on every row, so the table is
    # built from that and every row knows where it came from.
    #
    # The warehouse analysis stays for the window summary, which is the
    # recorded figure this tab has always shown.
    rows_source = "google"
    terms = sorted(google or [], key=lambda t: -float(t.get("cost") or 0))
    if google_error or google is None:
        rows_source = "warehouse"
        terms = sorted(analysis.get("terms") or [],
                       key=lambda t: -float(t.get("cost") or 0))
    fields = _context_line(context)
    why_chips = "".join(f"<small>{E(k)}</small>" for k, _v in fields) or \
        "<small>no business context saved</small>"

    rows = []
    for index, t in enumerate(terms):
        name = str(t.get("term") or "")
        verdict, reason = _rule(t)
        group = str(t.get("adGroupId") or "")
        campaign = str(t.get("campaignId") or "")
        # The row id is what the selection, the editor and any analysis all
        # refer to. It is the ad group and the query together, because that
        # pair is what Google actually served and what a negative applies to.
        row_id = f"{group}:{name}" if group else f"row{index}:{name}"
        where = ""
        if t.get("ad_group"):
            where = (f"<small class='sn-where'>{E(str(t.get('campaign') or ''))}"
                     f" &middot; {E(str(t.get('ad_group')))}</small>")
        links = ''.join("<button class='keyword-link' data-keyword-ref='"+E(str(k['keywordRef']))+"'>"
                        +E(str(k.get('keyword') or 'Keyword'))+" ↗</button><small>"
                        +E(str(k.get('matchType') or ''))+"</small>" for k in t.get('keywordLinks') or [])
        if not links:
            links = '<small>Link unavailable</small>' if t.get('linkageState') == 'unavailable' else '<small>No keyword reported</small>'
        rows.append(
            "<tr"
            f" data-row-id=\"{E(row_id)}\""
            f" data-term=\"{E(name)}\""
            f" data-adgroup=\"{E(group)}\""
            f" data-campaign=\"{E(campaign)}\""
            f" data-campaign-label=\"{E(str(t.get('campaign') or campaign))}\""
            f" data-group-label=\"{E(str(t.get('ad_group') or group))}\""
            f"{_metric_attrs(t)}>"
            "<td class='sn-check-cell'><input class='sn-check' type='checkbox' "
            f"data-term-select=\"{E(row_id)}\" {'disabled' if not group else ''} aria-label=\"Select {E(name)}\"></td>"
            f"<td><button class='term-open' data-row-id=\"{E(row_id)}\">"
            f"{E(name)} &#8599;</button>"
            f"<small>{E(reason)}</small>{where}</td>"
            f"<td>{_money(t.get('cost'), currency)}</td>"
            f"<td>{_num(t.get('clicks'))}</td>"
            f"<td>{_num(t.get('conversions'), 2)}</td>"
            f"<td class='matched-keyword'>{links}</td>"
            f"<td><span class='tag {'Keep' if verdict == 'Keep' else 'Review'}'>"
            f"{E(verdict)}</span></td>"
            f"<td class='why-cell' data-why-for=\"{E(row_id)}\">{why_chips}</td>"
            "</tr>")

    return (
        "<section id='terms' role='tabpanel' aria-labelledby='terms-tab' hidden>"
        + ("<p class='sn-unknown'>The warehouse read did not answer: " + E(terms_error) + ". Showing the scoped Google Ads read instead.</p>" if terms_error else '')
        +
        "<div class='terms-hero'><div><div class='eyebrow'>INTENT MEETS ECONOMICS</div>"
        "<h2>A click can be expensive.<br><span>The wrong customer costs more.</span></h2>"
        "<p>Separate business fit from performance before you decide what to keep.</p></div>"
        f"<div class='terms-stat'><strong data-summary-hero='terms'>{len(terms)}</strong>"
        "<span>filtered search term rows</span>"
        f"<small>Business context version {int(version or 0)}</small></div></div>"
        + _summary_markup(terms, currency, 'terms', capped=capped)
        +
        "<div class='section-head'><div><div class='eyebrow'>SEARCH TERM ANALYSIS</div>"
        "<h2>Understand the person behind the query.</h2></div></div>"
        "<div class='terms-toolbar'>"
        "<input id='term-search' aria-label='Find a query' placeholder='Find a query&hellip;'>"
        "<select id='term-campaign' aria-label='Filter by campaign'><option value=''>All campaigns</option></select>"
        "<select id='term-group' aria-label='Filter by ad group'><option value=''>All ad groups</option></select>"
        "<select id='term-keyword' aria-label='Filter by matched keyword'><option value=''>All matched keywords</option></select>"
        "<div><button class='selected' data-term-filter='all'>All</button>"
        "<button data-term-filter='Keep'>Converted</button>"
        "<button data-term-filter='Review'>No conversion</button></div></div>"
        "<p id='term-filter-status' class='filter-status' role='status'></p>"
        "<p class='readiness-note'>Analysis uses the displayed completed dates, interpreted in the ad account timezone. Stored runs name their source window.</p>"
        "<p class='why-note'>Metrics are observations, not recommendations. Without a current saved analysis, rows say Review. "
        "Select rows and run analysis for a recommendation grounded in the client’s business context and supporting evidence.</p>"
        + ("" if rows_source == "google" else
           "<p class='sn-unknown'>These rows come from the recorded warehouse "
           "data, which does not carry the ad group a query ran in"
           + (f": {E(google_error)}." if google_error else ".")
           + " Analysis and negative keywords need that ad group, so both are "
             "unavailable until the live read answers.</p>")
        + "<div id='term-selection-bar' hidden></div>"
        "<div id='term-negative-editor'></div>"
        "<div id='term-table' class='term-table'><table><thead><tr>"
        "<th class='sn-check-cell'><input class='sn-check' type='checkbox' "
        "id='select-visible' aria-label='Select every visible query'></th>"
        "<th>Search term</th><th>Spend</th><th>Clicks</th><th>Conversions</th>"
        "<th>Matched keyword</th><th>Recommendation</th><th>Why &middot; business context</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        f"<p>{len(terms)} loaded search term rows, read from {'the account' if rows_source == 'google' else 'the warehouse'}</p></div>"
        "<div class='method'><span>&#9678;</span><div>"
        "<strong>A conversion is evidence. It is not the whole verdict.</strong>"
        "<p>Business fit, sample size and conversion lag belong beside the "
        "metrics. Nothing on this page infers the matched keyword.</p>"
        "</div></div></section>")


def _match_panel(cong, cong_error, context, keywords, analyses,
                 analyses_error=""):
    try:
        from . import message_match
    except ImportError:
        import message_match
    if cong_error or not cong:
        return ("<section id='congruence' role='tabpanel' aria-labelledby='congruence-tab'>"
                + message_match.markup() + "<div class='method'><span>!</span><div>"
                "<strong>The ad and keyword read did not answer.</strong>"
                f"<p>{E(cong_error or 'No data returned')}. Nothing is shown "
                "here rather than a zero.</p></div></div></section>")
    low = cong.get("low_coverage") or []
    mixed = cong.get("mixed_urls") or []
    uncovered = cong.get("uncovered_terms") or []
    low_qs = cong.get("low_qs") or []
    fields = _context_line(context)
    lens = "".join(f"<dt>{E(k.replace('_', ' '))}</dt><dd>{E(v)}</dd>"
                   for k, v in fields) or \
        "<dt>Business context</dt><dd>Nothing saved yet</dd>"

    def table(title, head, body, empty, key):
        # The evidence tabs pick these four by position and by id, so an
        # empty one still holds its place (hidden) instead of dropping out.
        if not body:
            return (f"<div class='section-head'><div><h2>{E(title)}</h2></div>"
                    f"<span class='pill'>{E(empty)}</span></div>"
                    f"<div id='ev-{key}' class='term-table' hidden></div>")
        return (f"<div class='section-head'><div><h2>{E(title)}</h2></div></div>"
                f"<div id='ev-{key}' class='term-table'><table><thead><tr>{head}</tr></thead>"
                f"<tbody>{body}</tbody></table></div>")

    cover = "".join(
        f"<tr><td>{E(str(g.get('campaign') or ''))}</td>"
        f"<td>{E(str(g.get('ad_group') or ''))}</td>"
        f"<td>{_num(g.get('covered'))} of {_num(g.get('keywords'))}</td></tr>"
        for g in low)
    urls = "".join(
        f"<tr><td>{E(str(g.get('campaign') or ''))}</td>"
        f"<td>{E(str(g.get('ad_group') or ''))}</td>"
        f"<td>{_num(len(g.get('urls') or []))}</td></tr>" for g in mixed)
    unc = "".join(
        f"<tr><td>{E(str(t.get('term') or ''))}</td>"
        f"<td>{_num(t.get('cost'), 2)}</td></tr>" for t in uncovered[:15])
    qs = "".join(
        f"<tr><td>{E(str(k.get('keyword') or ''))}</td>"
        f"<td>{E(str(k.get('ad_group') or ''))}</td>"
        f"<td>{_num(k.get('quality_score'))}</td></tr>" for k in low_qs)

    return (
        "<section id='congruence' role='tabpanel' aria-labelledby='congruence-tab'>"
        + message_match.markup()
        + "<details class='ml-legacy'><summary>Account signals and existing copy tools</summary>"
        "<div class='analysis-hero'><div class='hero-intro'>"
        "<div class='eyebrow'>MESSAGE CONTINUITY</div>"
        "<h2>One customer.<br>One connected story.</h2>"
        "<p>Follow the promise from the search<br>to the ad to the landing page.</p>"
        "<div class='hero-meta'>"
        f"<span>{_num(cong.get('ads'))} ads read</span>"
        f"<span>{_num(cong.get('groups'))} ad groups</span>"
        f"<span>{_num(cong.get('keywords'))} keywords</span></div></div>"
        "<div class='journey'><div class='journey-label'><span>WHAT WAS CHECKED</span>"
        "<b>Keyword coverage, destinations and quality score</b></div>"
        "<div class='journey-nodes'>"
        "<div class='node'><small>01 / INTENT</small><div class='node-icon'>&#8981;</div>"
        f"<strong>{_num(cong.get('keywords'))}<br>keywords</strong>"
        f"<span>{_num(cong.get('keywords_scored'))} carry a quality score</span>"
        "<div class='node-status'>Read from the account</div></div>"
        f"<div class='connector {'break' if low else 'good'}'>{'&#8856;' if low else '&#8594;'}</div>"
        "<div class='node'><small>02 / PROMISE</small><div class='node-icon'>&#9636;</div>"
        f"<strong>{_num(cong.get('ads'))}<br>ads</strong>"
        f"<span>{len(low)} groups with limited literal keyword coverage</span>"
        f"<div class='node-status'>{'! Coverage gap' if low else 'Covered'}</div></div>"
        f"<div class='connector {'break' if mixed else 'good'}'>{'&#8856;' if mixed else '&#8594;'}</div>"
        f"<div class='node{' gap' if mixed else ''}'><small>03 / EXPERIENCE</small>"
        "<div class='node-icon'>&#9639;</div>"
        f"<strong>{len(mixed)}<br>split destinations</strong>"
        "<span>Groups with multiple destinations; intent needs review</span>"
        f"<div class='node-status'>{'Review destinations' if mixed else 'Single destination'}</div></div>"
        "</div><div class='journey-foot'><span class='signal'></span>"
        "<span>Every figure here was read from the account. Nothing is modelled.</span>"
        "</div></div></div>"
        "<div class='decision-layout'><article class='decision'>"
        "<div class='decision-top'><span class='index'>01</span><div>"
        "<small>WHAT TO LOOK AT FIRST</small>"
        "<h3>Literal coverage is a clue.<br>Review the meaning.</h3></div>"
        f"<div class='score'><strong>{len(low)}<span> groups</span></strong>"
        "<small>Counted, not scored</small></div></div>"
        "<p class='reason'>Headlines can express the same intent without repeating "
        "a keyword. These counts identify candidates for semantic review; they "
        "do not prove a message mismatch or a loss of conversions.</p>"
        "<div class='evidence-tabs' role='tablist' aria-label='Evidence'>"
        "<button class='selected' data-evidence='coverage'>Keyword coverage</button>"
        "<button data-evidence='urls'>Split destinations</button>"
        "<button data-evidence='terms'>Uncovered spend</button>"
        "<button data-evidence='qs'>Quality score</button></div>"
        "<div id='evidence-body' class='evidence-body'></div>"
        "<div class='decision-actions'>"
        "<button class='button primary' data-queue='Message Match review'>"
        "Add to review queue &#8594;</button>"
        "<small>No account changes</small></div></article>"
        "<aside class='support'><div class='support-title'>THE BUSINESS LENS "
        "<span>&#9678;</span></div><h3>Relevance is specific<br>to your business.</h3>"
        f"<dl>{lens}</dl>"
        "<button data-context>Edit business context &#8599;</button>"
        "<div class='support-note'>Every grounded analysis quotes these fields "
        "and records the version it ran against.</div></aside></div>"
        + table("Ad groups whose copy misses their keywords",
                "<th>Campaign</th><th>Ad group</th><th>Keywords covered</th>",
                cover, "None found", "coverage")
        + table("Ad groups with multiple destinations",
                "<th>Campaign</th><th>Ad group</th><th>Destinations</th>",
                urls, "None found", "urls")
        + table("Spend on queries no headline says",
                "<th>Search term</th><th>Spend</th>", unc, "None found", "terms")
        + table("Keywords with a low quality score",
                "<th>Keyword</th><th>Ad group</th><th>Quality score</th>",
                qs, "None reported", "qs")
        # The Master Analysis and its Landing Page and Quality sibling, which
        # are two views of the same finding rather than two sections.
        + "<div class='section-head'><div>"
          "<div class='eyebrow'>ANALYSIS &#8594; REPLACEMENT COPY</div>"
          "<h2>Don&#8217;t stop at the diagnosis.</h2>"
          "<p>Every finding stays attached to its campaign, its ad and the "
          "business context version it ran against.</p></div></div>"
          "<div class='evidence-tabs' role='tablist' aria-label='Analysis view'>"
          "<button class='selected' data-match-view='analysis'>Master analysis</button>"
          "<button data-match-view='quality'>Landing Page &amp; Quality</button></div>"
        # Round 85 (Jefe): "change history should not be in landing page and
        # quality either". Other journeys is the record of past runs, and it
        # was rendered as a sibling of both panes, so it stayed on screen under
        # Landing Page & Quality. It belongs inside the analysis pane.
        + "<div id='match-analysis'>" + _master_table(analyses, analyses_error)
        + _copy_workspace() + _other_journeys(analyses) + "</div>"
        + "<div id='match-quality' hidden>"
        + _quality_panel(keywords, bool(analyses)) + "</div>"
        + "</details></section>")




def _copy_workspace():
    """The approved copy tools, in Google's own named slots.

    Round 79 (Jefe): "you missed these options on the copy workspace." He is
    right: a flat list of drafts is not the workspace. An ad has Headline 1,
    Headline 2, Headline 3, Description 1 and Description 2, and a landing page
    has an H1 and an intro and a final CTA. The slots are the thing.

    Call ad copy is gone, and that is his correction too. Google has set the
    retirement of call only ads and is moving advertisers to responsive search
    ads with a call asset instead. The call asset already lives in Manage with
    the other five asset types, which is where it belongs now.

    Nothing here is a fixture. Every panel starts empty and says so.
    """
    return (
        "<div class='copy-studio' id='copy-studio'>"
        "<div class='section-head'><div>"
        "<div class='eyebrow'>COPY WORKSPACE</div>"
        "<h2>Make the next version more relevant.</h2></div>"
        "<select id='copy-type' aria-label='Copy format'>"
        "<option value='rsa'>Search / RSA copy</option>"
        "<option value='pmax'>PMax assets</option>"
        "<option value='landing'>Landing page copy</option>"
        "</select></div>"
        # Round 82 (Jefe): "making them search by the id is inconvenient
        # nobody does that it should be by enabled paused, campaign, ad group,
        # then ad." The id boxes are gone. They were a placeholder that
        # outstayed their welcome; nobody knows an ad id by heart.
        "<div class='ad-picker' id='ad-picker'>"
        "<div class='picker-head'>"
        "<h3>Pick the ad</h3>"
        "<div class='picker-status' role='group' aria-label='Serving status'>"
        "<label><input type='checkbox' id='pick-enabled' checked> Enabled</label>"
        "<label><input type='checkbox' id='pick-paused' checked> Paused</label>"
        "</div>"
        "<button class='button' id='pick-load'>Load the account</button>"
        "</div>"
        "<div class='picker-grid'>"
        "<label>Campaign<select id='pick-campaign' disabled>"
        "<option value=''>Load the account first</option></select></label>"
        "<label>Ad group<select id='pick-adgroup' disabled>"
        "<option value=''>Pick a campaign</option></select></label>"
        "<label>Ad<select id='pick-ad' disabled>"
        "<option value=''>Pick an ad group</option></select></label>"
        "</div>"
        "<p class='sn-status' id='pick-status'>Nothing has been read yet. This "
        "lists the responsive search ads in the account, which are the ones "
        "September can read and write.</p>"
        "<div id='pick-batch'></div>"
        "<input type='hidden' id='copy-adgroup'><input type='hidden' id='copy-ad'>"
        "<label class='picker-asset' hidden id='copy-assetgroup-row'>"
        "PMax asset group ID"
        "<input id='copy-assetgroup' inputmode='numeric'></label>"
        "</div>"
        "<p class='sn-status' id='copy-inputs-note' hidden></p>"
        "<div class='copy-page'>"
        "<h3>Landing page</h3>"
        "<p id='copy-page-lead'>September reads the page from the ad\u2019s own "
        "final URL, so there is nothing to paste. What it records is the URL it "
        "asked for, the URL it ended on, the status a visitor would have got, "
        "and a hash of what came back.</p>"
        "<p class='sn-status' id='copy-page-status'>No page has been read yet.</p>"
        "<button class='button' id='copy-capture'>Read the page</button>"
        "<details class='paste-fallback'><summary>Or paste it, if the page "
        "cannot be fetched</summary>"
        "<label>Exact ad final URL<input id='copy-url' placeholder='https://'></label>"
        "<label>Visible landing page text<textarea id='copy-page-text' rows='4'></textarea></label>"
        "<button class='button' id='copy-save-page'>Save pasted text</button>"
        "<small>Pasted text is recorded as text a person supplied, not as a "
        "capture, and the page audit cannot run on it.</small>"
        "</details></div>"
        "<button class='button primary' id='copy-generate'>Generate drafts</button>"
        "<p class='sn-status' id='copy-status'>Nothing has been generated yet. "
        "No draft is shown until Message Match runs against this ad and this "
        "page snapshot.</p>"
        "<div id='copy-editor'></div>"
        "<div id='copy-apply-panel'></div>"
        "<p id='copy-warning'>Drafts are hypotheses for review. No predicted "
        "score increase and no claimed lift. Every claim in a draft needs "
        "checking against approved proof before it is published.</p>"
        "<button class='button' id='export-copy' disabled>Download drafts</button>"
        "</div>")


def _pp(pair, invert=False):
    """A percentage point move, with the direction Google's own metric means.

    Round 78 (Jefe). A loss metric going UP is deterioration, so its arrow is
    red and points up. Share going DOWN is deterioration, so its arrow is red
    and points down. The same number means opposite things on the two, and a
    single "bigger is better" rule would colour half of them backwards.
    """
    if not isinstance(pair, dict):
        return "", "", ""
    now, was = pair.get("current"), pair.get("previous")
    if not isinstance(now, (int, float)) or not isinstance(was, (int, float)):
        return "", "", ""
    delta = (now - was) * 100
    if abs(delta) < 0.05:
        return f"{now * 100:.0f}%", "", f"Previously {was * 100:.0f}%"
    adverse = (delta < 0) if invert else (delta > 0)
    arrow = "&#8593;" if delta > 0 else "&#8595;"
    move = (f"<span class='{'neg' if adverse else 'pos'}'>{arrow} "
            f"{abs(delta):.0f} pp</span>")
    return f"{now * 100:.0f}%", move, f"Previously {was * 100:.0f}%"


def _reach_card(reach, reach_error, scope):
    """Reach and competition, read from the account rather than illustrated.

    Round 78 (Jefe): "your version misses these elements that are mandatory."
    He is right that it belongs here. I left it out of round 75 because the
    preview's figures are invented, which was the wrong conclusion: the answer
    was to read the real ones, not to drop the card. Round 69 already built
    that read, so this is it at campaign scope.

    Google censors impression share at both ends, returning a marker rather
    than a number below ten percent and above ninety. A censored metric is
    shown as censored. It is never plotted as 9.99 percent.
    """
    if reach_error or not reach:
        return ("<div class='reach-card'><div class='reach-head'>"
                "<div><div class='eyebrow'>REACH &amp; COMPETITION</div>"
                "<h2>See the change. Inspect the cause.</h2></div></div>"
                "<p class='sn-unknown'>The comparison could not be read"
                + (f": {E(reach_error)}" if reach_error else "")
                + ". Nothing is shown here rather than a zero.</p></div>")
    tiles = []
    for key, label, invert, why_key in (
            ("share", "Search impression share", True, "shareUnavailable"),
            ("rank", "Search lost IS (rank)", False, "rankUnavailable"),
            ("budget", "Search lost IS (budget)", False, "budgetUnavailable")):
        pair = reach.get(key)
        value, move, previous = _pp(pair, invert=invert)
        if not value:
            why = reach.get(why_key) or {}
            said = " / ".join(x for x in (why.get("current"), why.get("previous")) if x)
            tiles.append(
                f"<div class='reach-tile'><small>{E(label)}</small>"
                "<strong class='reach-absent'>Not comparable</strong>"
                f"<span>{E(said or 'Google did not return this metric.')}</span></div>")
            continue
        # Round 83 (Jefe): "audit all google ads sections and every button".
        # These were rendered and styled since round 78 and no script has ever
        # listened for them, so clicking Inspect did nothing at all. The figures
        # behind the button travel with it now, and the script opens them.
        why = reach.get(why_key) or {}
        inspect = ("" if key == "share" else
                   f"<button class='reach-inspect' data-inspect='{E(key)}' "
                   f"data-inspect-label='{E(label)}' "
                   f"data-inspect-now='{E(str(pair.get('current')))}' "
                   f"data-inspect-was='{E(str(pair.get('previous')))}' "
                   f"data-inspect-why='{E(str(why.get('current') or ''))}'>"
                   "Inspect &#8599;</button>")
        tiles.append(
            f"<div class='reach-tile'><small>{E(label)}</small>"
            f"<strong>{value} {move}</strong>{inspect}"
            f"<span>{E(previous)}</span></div>")
    return (
        "<div class='reach-card'><div class='reach-head'>"
        "<div><div class='eyebrow'>REACH &amp; COMPETITION</div>"
        "<h2>See the change. Inspect the cause.</h2>"
        f"<p>{E(scope)}</p></div>"
        f"<small>{E(str(reach.get('source') or ''))}</small></div>"
        f"<div class='reach-tiles'>{''.join(tiles)}</div></div>")


_LEVELS = {"ABOVE_AVERAGE": "Above average", "AVERAGE": "Average",
           "BELOW_AVERAGE": "Below average"}


# What the forensic audit reads straight off the document, as opposed to what
# September still cannot measure. Keeping this list beside the table stops the
# table claiming either too much or too little.
# Round 85 (Jefe): "the thing for the landing page and quality are not
# correct". Hero and destination was reported as "September does not measure
# this yet" unless an analysis already existed, but the forensic audit reads
# the H1, the heading order and where the first call to action sits straight
# from the page's own HTML. It is audited whether or not a run has happened.
_AUDITED = ("Hero and destination", "Product answers and FAQ",
            "Metadata and redirects", "Proof and claims")


def _quality_panel(keywords, analysed):
    """Google's diagnostic, and September's page review, kept apart.

    Round 78. Both belong on the page and they are different things. Google's
    score is a keyword level diagnostic and Google says outright it is not the
    auction calculation. September's own page checks are checks, and most of
    them honestly report that they have not been run.
    """
    def tile(label, value, note=""):
        return (f"<div><small>{E(label)}</small><strong>{E(value)}</strong>"
                + (f"<p>{E(note)}</p>" if note else "") + "</div>")

    head = tile("Google quality score", "Choose a scoped review",
                "Read exact ad-group keywords in the Message Match report above")
    method = ("Google Quality Score belongs to a keyword. It is not a score "
              "for a URL or a proposed page. A page draft changes no Google "
              "diagnostic until it is implemented and Google observes it; "
              "this workspace predicts no score uplift.")

    checks = (
        ("Hero and destination", "Does the page open on what the ad promised"),
        ("Product answers and FAQ", "Can the visitor evaluate the offer"),
        ("Proof and claims", "Is every claim backed by approved evidence"),
        ("Mobile CTA and form", "Does the action work on a phone"),
        ("Load and Core Web Vitals", "Can the visitor reach the offer"),
        ("Conversion tracking", "Does the goal actually record"),
        ("Location and language", "Does the page match the service area"),
        ("Metadata and redirects", "Does the destination describe itself"))
    rows = []
    for name, question in checks:
        if name == "Hero and destination" and analysed:
            state, action = ("Read from the page snapshot you supplied",
                             "See the drafts in the copy workspace")
        elif name in ("Proof and claims", "Product answers and FAQ") and analysed:
            state, action = ("Review required",
                             "Check every claim against approved proof")
        elif name in _AUDITED:
            # Round 82: these stopped being aspirations. The forensic audit
            # reads them from the page's own HTML, so the honest state is
            # "run it", not "not measured".
            state, action = ("Read by the forensic audit",
                             "Run the audit below and it reports this from the "
                             "page itself")
        else:
            state, action = ("Not checked here",
                             "September does not measure this yet, so it is "
                             "not reported as passing")
        rows.append(f"<tr><td>{E(name)}</td><td>{E(question)}</td>"
                    f"<td>{E(state)}</td><td>{E(action)}</td></tr>")

    return (
        f"<div class='terms-summary quality-summary'>{head}</div>"
        "<div class='method'><span>&#9678;</span><div>"
        "<strong>Google&#8217;s diagnostic and our page review stay separate.</strong>"
        f"<p>{E(method)}</p></div></div>"
        "<div class='term-table'><table><thead><tr>"
        "<th>Page requirement</th><th>What it answers</th>"
        "<th>Evidence status</th><th>What to do</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
        "<div class='page-audit' id='page-audit'>"
        "<div class='section-head'><div>"
        "<div class='eyebrow'>FORENSIC PAGE AUDIT</div>"
        "<h2>Take the page apart before rewriting it.</h2>"
        "<p>Element by element, from the page\u2019s own HTML: what is on it, "
        "what job each piece may be doing, and hypotheses to review. "
        "This is not evidence of lost conversions.</p></div>"
        "<button class='button primary' id='audit-run' disabled>"
        "Audit this page</button></div>"
        # Round 85 (Jefe): the audit lived behind a button that could only be
        # enabled from the copy workspace, and the copy workspace is in the
        # other pane. From here it was a dead control with an instruction
        # pointing at something you could not see. The picker is one element
        # and it moves to whichever pane is open, so there is one selection,
        # not two that can disagree.
        "<div id='audit-picker-host'></div>"
        "<p class='sn-status' id='audit-status'>Pick the ad above. September "
        "reads the page from that ad\u2019s own final URL, so there is nothing "
        "to paste. The audit works from the HTML, so it can see heading order, "
        "alt text and where the first call to action actually sits. It cannot "
        "run on pasted text.</p>"
        "<div id='audit-body'></div></div>"
        "<button class='button' id='quality-copy'>"
        "Open the landing page copy workspace &#8594;</button>")


def _master_table(analyses, analyses_error=""):
    """Every Master Analysis column, and an honest row where nothing has run.

    Round 78 (Jefe): the columns are mandatory. What is not mandatory is
    inventing a figure to fill one. An ad nobody has analysed says so and
    carries the button that analyses it; a score appears only when a run
    produced one.
    """
    rows = []
    for held in analyses:
        result = held.get("result") or {}
        ident = held.get("id") or ""
        score = result.get("assessmentScore")
        score_cell = (f"{int(score)} / 100<small>September assessment, "
                      "not Google Quality Score</small>"
                      if isinstance(score, (int, float)) else
                      "<span class='sw-muted'>Not assessed</span>")
        made = result.get("drafts") or []
        drafts = {d.get("kind") for d in made}
        pmax = held.get("campaignType") == "PMAX"

        # Round 81 (Jefe): "in the suggested ad copy and suggested landing page
        # column i see read/edit ad copy". Fair. A column called Suggested ad
        # copy that holds only a button is not showing you the suggestion. The
        # cell now leads with the line the run actually wrote, and the button
        # under it opens the rest.
        def preview(kinds):
            lines = [str(d.get("text") or "") for d in made
                     if d.get("kind") in kinds and d.get("text")]
            if not lines:
                return ""
            first = lines[0]
            rest = len(lines) - 1
            return (f"<span class='draft-peek'>&ldquo;{E(first)}&rdquo;</span>"
                    + (f"<small>{rest} more line"
                       + ("s" if rest != 1 else "") + " in this run</small>"
                       if rest else ""))

        # Round 80 (Jefe): these buttons were rendered and never wired, and
        # they carried no ids for the workspace to open even if they had been.
        ids = (f" data-ad-group='{E(str(held.get('adGroupId') or ''))}'"
               f" data-ad-id='{E(str(held.get('adId') or ''))}'"
               f" data-asset-group='{E(str(held.get('assetGroupId') or ''))}'")

        def button(label, kind, available, kinds=()):
            if not available:
                return ("<span class='sw-muted'>Not applicable to this "
                        + ("asset group" if kind == "rsa" else "ad") + "</span>")
            return (preview(kinds)
                    + f"<button class='button' data-open-draft='{E(ident)}' "
                    f"data-draft-kind='{E(kind)}'{ids}>{label}</button>")

        rows.append(
            "<tr>"
            f"<td>{E(str(held.get('campaign') or ''))}</td>"
            f"<td>{E(str(held.get('adGroup') or ''))}</td>"
            f"<td>{E(str(held.get('ad') or ident))}</td>"
            f"<td>{E('PMax message consistency' if pmax else 'Search to landing page')}</td>"
            f"<td>{score_cell}</td>"
            f"<td>{E(str(result.get('finding') or 'Not analysed yet'))}</td>"
            f"<td class='why-cell'>{E(str(result.get('why') or ''))}"
            f"<small>Context version {int(held.get('contextVersion') or 0)}"
            + (" &middot; stale" if held.get("stale") else "")
            + _applied_note(held) + "</small></td>"
            f"<td>{button('Read / edit ad copy', 'rsa', not pmax and 'headline' in drafts, ('headline', 'description'))}</td>"
            f"<td>{button('Read / edit PMax draft', 'pmax', pmax and 'long_headline' in drafts, ('long_headline', 'headline'))}</td>"
            f"<td>{button('Read / edit page draft', 'landing', 'landing_page' in drafts, ('landing_page',))}</td>"
            "</tr>")
    if not rows and analyses_error:
        # Round 85: a read that did not answer is not a client with no runs.
        # Saying "nothing has been analysed yet" over a failed read is the
        # page inventing an absence, which is the one thing it must not do.
        rows.append(
            "<tr><td colspan='10' class='sw-muted'>The record of past runs did "
            f"not load: {E(analyses_error)}. Any analyses already stored are "
            "unchanged and are not shown rather than shown as none. Reload to "
            "retry.</td></tr>")
    elif not rows:
        rows.append(
            "<tr><td colspan='10' class='sw-muted'>Nothing has been analysed "
            "for this client yet. This table is the record of runs, not a "
            "live read, so it fills the first time Message Match runs against "
            "an ad and stays filled afterwards. Save the business context "
            "above, then generate drafts in the copy workspace below and the "
            "run appears here with its campaign, its ad group, its ad, its "
            "reasoning and its drafts.</td></tr>")
    return (
        "<div class='term-table master-table'><table><thead><tr>"
        "<th>Campaign</th><th>Group</th><th>Ad</th><th>Analysis type</th>"
        "<th>Match score</th><th>Primary finding</th>"
        "<th>Why &middot; business context</th>"
        "<th>Suggested ad copy</th>"
        "<th>Suggested PMax asset</th><th>Suggested landing page copy</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>")


def _applied_note(held) -> str:
    """Round 542 (circles audit Oct 24, rank 29): a draft whose reviewed edit
    was applied to the ad says so, with the day; a draft written after that
    apply replaces the record, so the note never outlives its draft."""
    applied = held.get("applied") if isinstance(held.get("applied"), dict) else None
    if not applied:
        return ""
    day = str(applied.get("at") or "")[:10]
    return " &middot; applied to the ad" + (f" {E(day)}" if day else "")


def _other_journeys(analyses):
    """The other analyses, each with what it scored and where it breaks."""
    if not analyses:
        return ""
    rows = []
    for held in analyses:
        result = held.get("result") or {}
        score = result.get("assessmentScore")
        band = ("green-text" if isinstance(score, (int, float)) and score >= 85
                else "amber-text" if isinstance(score, (int, float)) else "")
        shown = (f"{int(score)}" if isinstance(score, (int, float)) else "&mdash;")
        gap = bool(result.get("drafts"))
        rows.append(
            f"<button data-open-draft='{E(str(held.get('id') or ''))}' "
            "data-draft-kind='landing'>"
            f"<span class='mini-score {band}'>{shown}</span>"
            f"<span><strong>{E(str(held.get('adGroup') or held.get('id') or ''))}</strong>"
            f"<small>{E(str(result.get('finding') or 'Not analysed yet'))}</small></span>"
            "<span class='mini-flow'>Intent <i></i> Ad "
            f"<i class='{'bad' if gap else ''}'></i> Page</span>"
            "<span>Read the drafts &#8599;</span></button>")
    return ("<div class='section-head'><div><div class='eyebrow'>OTHER JOURNEYS</div>"
            "<h2>See where the story breaks.</h2></div>"
            "<small>September&#8217;s own assessment, never measured lift</small>"
            "</div>"
            f"<div class='journey-list'>{''.join(rows)}</div>")


def _keyword_panel(bundle, currency):
    bundle = bundle or {}
    rows = []
    for k in bundle.get('keywords') or []:
        d = k['decision']
        rows.append(f"<tr data-keyword='{E(str(k['keyword']).lower())}' data-kw-campaign='{E(k['campaignId'])}' data-kw-group='{E(k['adGroupId'])}'{_metric_attrs(k)}>"
                    f"<td><input type='checkbox' data-keyword-select='{E(k['keywordRef'])}' aria-label='Select {E(k['keyword'])}'></td>"
                    f"<td><button class='keyword-link' data-keyword-ref='{E(k['keywordRef'])}'>{E(k['keyword'])} ↗</button>"
                    f"<small>{E(k['matchType'])} · {E(k['status'])}<br>{E(k['campaign'])} / {E(k['ad_group'])}</small></td>"
                    f"<td>{_money(k['cost'],currency)}</td><td>{_num(k['conversions'],2)}</td>"
                    f"<td>{_money(d['cpa'],currency)}</td><td>{_money(d['zeroConversionQuerySpend'],currency)}</td>"
                    f"<td>{E(str(k.get('qualityScore') or 'Not reported'))}</td>"
                    f"<td><span class='tag Review'>Review</span></td>"
                    f"<td class='why-cell' data-keyword-why='{E(k['keywordRef'])}'><div class='why-analysis'>"
                    "<p>No current business-context analysis loaded. Select this keyword and run analysis.</p>"
                    f"<details class='reason-evidence'><summary>Business context and supporting evidence</summary><p>{E(d['why'])}</p>"
                    "<p>This is an arithmetic observation, not a saved AI recommendation.</p></details></div></td></tr>")
    return ("<section id='keywords' role='tabpanel' aria-labelledby='keywords-tab' hidden>"
            "<div class='terms-hero'><div><div class='eyebrow'>KEYWORD ANALYSIS</div>"
            "<h2>Keep the opportunity.<br><span>Find what is costing it.</span></h2>"
            "<p>Keyword totals, the queries behind them, and competitive evidence in one decision.</p></div>"
            f"<div class='terms-stat'><strong data-summary-hero='keywords'>{len(bundle.get('keywords') or [])}</strong><span>filtered keyword rows</span></div></div>"
            + _summary_markup(bundle.get('keywords') or [],currency,'keywords',not bundle or bool(bundle.get('keywordError')) or bundle.get('state') == 'unavailable', capped=bundle.get('capped'))
            +
            "<p class='why-note'>These initial recommendations are arithmetic prompts. Run analysis for business-context reasoning. "
            "A converting keyword can still be unprofitable; a zero-conversion query is not automatically irrelevant.</p>"
            f"<p class='sn-unknown'>{E(bundle.get('keywordError') or bundle.get('mappingError') or ('Keyword evidence unavailable.' if not bundle else bundle.get('coverageNote','')))}</p>"
            + ("<p class='sn-unknown'>The read reached 5,000 rows. Scenarios are withheld; narrow the account scope before acting.</p>" if bundle.get('capped') else '')
            + "<div class='terms-toolbar'><input id='keyword-search' aria-label='Find a keyword' placeholder='Find a keyword…'>"
            "<select id='keyword-campaign' aria-label='Filter keywords by campaign'><option value=''>All campaigns</option></select>"
            "<select id='keyword-group' aria-label='Filter keywords by ad group'><option value=''>All ad groups</option></select>"
            "<button class='button primary' id='keyword-run' disabled>Analyze selected keywords</button></div>"
            "<p id='keyword-status' role='status'>Select up to 20. Analysis and inspection use the displayed account date window.</p>"
            "<div class='term-table'><table><thead><tr><th>Select</th><th>Keyword / scope</th><th>Spend</th><th>Conversions</th>"
            "<th>CPA</th><th>Reported query spend · no conversions</th><th>Quality Score</th><th>Recommendation</th><th>Why &middot; business context</th></tr></thead>"
            f"<tbody id='keyword-rows'>{''.join(rows)}</tbody></table></div></section>")


def render(slug, currency, analysis, terms_error, cong, cong_error,
           context, version, csrf, google=None, google_error="",
           reach=None, reach_error="", reach_scope="", keywords=None,
           analyses=None, client_name="", window_label="",
           analyses_error="", source=None, keyword_bundle=None, reach_frame=""):
    """The whole Optimization body: two tools, one context, one review gate."""
    fields = _context_line(context)
    label = ((f"{E(client_name)} &middot; version {int(version)}" if client_name
              else f"Version {int(version)}") if version
             else "No business context saved")
    return (
        "<div class='opt'>"
        "<div class='page-head'><div>"
        "<div class='eyebrow'><span class='live-dot'></span> SEPTEMBER INTELLIGENCE</div>"
        "<h1>Find the friction.<br><span>Make the next move.</span></h1>"
        "<p>Your business context. Your campaign evidence.<br>"
        "A clearer reason behind every recommendation.</p></div>"
        "<div class='head-controls'><button class='context-chip' data-context>"
        "<span class='context-orbit'>&#9678;</span><span><small>BUSINESS CONTEXT</small>"
        f"<strong id='context-label'>{label}</strong></span><span>&#8599;</span></button>"
        "<button class='button primary' data-review>Review decisions "
        "<span id='queue-count'>0</span> &#8594;</button>"
        "<small>Every change starts with your review.</small></div></div>"
        + _evidence_rail(context, version, google, google_error, analyses, analyses_error)
        # Round 132 (L22): where a follow up's approved path opens (the
        # Manage approval for one setup fix, prepared for a person's review).
        + "<section id='approved-fix' class='approved-fix card' aria-live='polite' hidden></section>"
        # Round 664: the card arrives in its own frame when the host gives one.
        + (reach_frame or _reach_card(reach, reach_error, reach_scope))
        + "<div class='modebar'><div role='tablist' aria-label='Optimization tools'>"
        "<button id='congruence-tab' role='tab' aria-controls='congruence' tabindex='0' aria-selected='true' data-jump='congruence'>"
        "<span>&#9671;</span> Message Match <small>01</small></button>"
        "<button id='keywords-tab' role='tab' aria-controls='keywords' tabindex='-1' aria-selected='false' data-jump='keywords'>"
        "<span>◈</span> Keyword Analysis <small>02</small></button>"
        "<button id='terms-tab' role='tab' aria-controls='terms' tabindex='-1' aria-selected='false' data-jump='terms'>"
        "<span>&#8981;</span> Search Term Analysis <small>03</small></button></div>"
        f"<span class='period' id='opt-period'>{E(window_label)}</span></div>"
        + ("" if currency else "<p class='muted'>Currency not recorded as one currency for this Google Ads "
           "account, so its amounts are shown as numbers without a currency code.</p>")
        + _match_panel(cong, cong_error, context, keywords, analyses or [],
                       analyses_error)
        + _terms_panel(analysis, terms_error, google, google_error,
                       currency, context, version, capped=(keyword_bundle or {}).get('capped', False))
        + _keyword_panel(keyword_bundle,currency)
        + "<script type='application/json' id='keyword-evidence'>" + json.dumps(keyword_bundle or {},ensure_ascii=True).replace('<','\\u003c') + "</script>"
        + "<footer class='bottom-note'>Built around your business. Grounded in "
          "evidence. Reviewed by you.<span>September / Optimization</span></footer>"
        "<dialog id='drawer' class='opt-drawer'><div class='drawer-head'>"
        "<span class='eyebrow' id='drawer-kicker'>BUSINESS CONTEXT</span>"
        "<button id='close-drawer' aria-label='Close panel'>&times;</button></div>"
        "<div id='drawer-body'></div></dialog>"
        "<div id='toast' role='status' aria-live='polite'></div>"
        f"<div id='opt-config' hidden data-slug='{E(slug)}' data-csrf='{E(csrf)}' "
        f"data-currency='{E(currency)}' "
        f"data-window-start='{E(str((source or {}).get('start') or ''))}' data-window-end='{E(str((source or {}).get('end') or ''))}' "
        f"data-rows-source='{'google' if google is not None and not google_error else 'warehouse'}' "
        f"data-context-fields='{E(','.join(k for k, _ in fields))}'></div>"
        "</div>")
