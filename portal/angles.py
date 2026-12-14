"""Human assigned message families. No inferred tags or lifetime claims."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
import html
import json
import math
import re

MAX_DOCS = 2000
MAX_PUBLICATIONS = 20000  # one row per account per day over up to 733 days of history
MAX_ROWS = 100000
HISTORY_DAYS = 366


def number(value):
    if value is None or value == "":
        return None
    try:
        n = float(value)
    except (ValueError, TypeError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def collection(db, parent, slug):
    return db.collection(parent).document(slug).collection("creative_families")


def documents(ref):
    docs = list(ref.limit(MAX_DOCS + 1).stream())
    if len(docs) > MAX_DOCS:
        raise ValueError("The family document limit was exceeded. Narrow or archive the client's vocabulary before retrying.")
    return [d.to_dict() for d in docs]


def key(account, ad):
    return hashlib.sha256(f"{account}:{ad}".encode()).hexdigest()


def assignment(form, actor):
    account, ad = str(form.get("account_id", "")), str(form.get("ad_id", ""))
    family = str(form.get("message_family", "")).strip()
    if not re.fullmatch(r"[0-9]{1,40}", account) or not re.fullmatch(r"[0-9]{1,40}", ad):
        raise ValueError("Choose an ad with a valid account and ad identifier.")
    if len(family) > 120 or any(ord(c) < 32 for c in family):
        raise ValueError("Use a message family of at most 120 characters without control characters.")
    return {"account_id": account, "ad_id": ad, "message_family": family or None,
            "assigned_by": actor, "assigned_at": datetime.now(timezone.utc).isoformat()}


def vocabulary(tags, briefs):
    return sorted({r["message_family"] for r in tags + briefs if r.get("message_family")})


def fetch(dash, slug, token, start, end, camp="", adset="", lens="", now=None):
    """Explicit partitions, full pagination through the capped existing reader.

    Atomic daily snapshots certify absent delivering-ad days. Legacy missing
    days remain unknown until a complete snapshot covers them.
    """
    start, end = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    if end < start or (end - start).days >= HISTORY_DAYS:
        raise ValueError("Choose a creative window of at most 366 days.")
    now = now or datetime.now(timezone.utc)
    utc_day = now.astimezone(timezone.utc).date()
    earliest = min(start, utc_day - timedelta(days=HISTORY_DAYS))
    if (utc_day - earliest).days > 2 * HISTORY_DAYS:
        raise ValueError("This window exceeds the angle history budget. Choose a more recent window.")
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    params = [dash._p("slug", slug), dash._p("hs", earliest, "DATE"),
              dash._p("he", utc_day, "DATE"), dash._p("cs", start, "DATE"),
              dash._p("ce", end, "DATE"), dash._p("camp", camp),
              dash._p("adset", adset), dash._p("lens", lens)]
    sql = f"""WITH actions AS (
      SELECT ad_id, date,
        IF(COUNT(*) != 1 OR COUNTIF(actions IS NULL)>0, NULL, SUM(actions)) AS results
      FROM `{p}.meta_actions_ads`
      WHERE client_slug=@slug AND date BETWEEN @cs AND @ce AND action_type=@lens
      GROUP BY ad_id, date
    )
    SELECT m.account_id, m.ad_id, m.ad_name, m.currency, m.date, m.impressions, m.spend,
      IF(@lens='', m.primary_conversions, a.results) AS results
    FROM `{p}.meta_ads` m
    LEFT JOIN actions a USING(ad_id, date)
    WHERE m.client_slug=@slug AND m.date BETWEEN @hs AND @he
      AND (@camp='' OR m.campaign_name=@camp)
      AND (@adset='' OR m.adset_id=@adset OR m.adset_name=@adset)
    ORDER BY m.account_id, m.ad_id, m.date LIMIT {MAX_ROWS + 1}"""
    rows = dash._rows(sql, params, token)
    if len(rows) > MAX_ROWS:
        raise ValueError("The angle row budget was exceeded. Narrow the campaign or ad set and retry.")
    publications = dash._rows(f"""SELECT * FROM `{p}.meta_daily_publications`
      WHERE client_slug=@slug AND date BETWEEN @hs AND @he
      ORDER BY account_id, date LIMIT {MAX_PUBLICATIONS + 1}""", params, token)
    if len(publications) > MAX_PUBLICATIONS:
        raise ValueError("Daily publication budget exceeded. Ask the administrator to review this client's history.")
    rows, completed = apply_publications(rows, publications, start, end, camp, adset, lens, now)
    return rows, completed, earliest


class PublicationState(dict):
    """Account clock plus the dates certified by the independently stored snapshot."""
    def __init__(self):
        super().__init__()
        self.receipts = {}


def apply_publications(legacy, publications, start, end, camp="", adset="", lens="", now=None):
    now = now or datetime.now(timezone.utc)
    state = PublicationState()
    seen, decoded, zones = set(), [], defaultdict(set)
    payload_bytes = 0
    for pub in publications:
        account, day = str(pub['account_id']), date.fromisoformat(str(pub['date']))
        key = (account, day)
        if key in seen or pub.get('scope') != 'impressions_gt_zero_daily_v1' or not pub.get('run_id'):
            raise ValueError("Duplicate or unsupported daily publication; repair the account/day snapshot.")
        seen.add(key)
        zone = pub['report_timezone']
        complete_day = now.astimezone(ZoneInfo(zone)).date() - timedelta(days=1)
        if day > complete_day or not pub.get('currency') or not pub.get('published_at'):
            raise ValueError("Daily publication is missing currency, publication time or completed-day evidence.")
        zones[account].add(zone)
        payload_bytes += len(pub['payload'].encode())
        if payload_bytes > 64000000:
            raise ValueError('Daily publication payload budget exceeded; narrow the history.')
        items = json.loads(pub['payload'])
        if not isinstance(items, list):
            raise ValueError("Daily publication payload is not a list.")
        receipt = {k: pub[k] for k in ('run_id','published_at','scope','report_timezone','currency')}
        state.receipts[key] = receipt
        for r in items:
            if len(decoded) >= MAX_ROWS:
                raise ValueError('Daily publication ad-day budget exceeded; narrow the history.')
            if (str(r.get('account_id')) != account or str(r.get('date_start')) != str(day)
                    or str(r.get('date_stop')) != str(day) or not r.get('ad_id')):
                raise ValueError("Daily publication contains a foreign account or invalid ad day.")
            if camp and r.get('campaign_name') != camp:
                continue
            if adset and adset not in (r.get('adset_id'), r.get('adset_name')):
                continue
            action = lens or pub['primary_action']
            actions = r.get('actions')
            # A returned actions list declares its reported event set; an omitted event
            # is zero within that list. A missing list/value remains unknown.
            matches = [x.get('value') for x in actions if isinstance(x, dict) and x.get('action_type') == action] if isinstance(actions, list) else []
            decoded.append(dict(account_id=account, ad_id=str(r['ad_id']), ad_name=r.get('ad_name'),
                                date=str(day), currency=pub['currency'], spend=number(r.get('spend')),
                                impressions=number(r.get('impressions')),
                                results=(number(matches[0]) if len(matches) == 1 else 0 if not matches and isinstance(actions, list) else None),
                                publication=receipt))
    for account, values in zones.items():
        if len(values) != 1:
            raise ValueError("Account timezone changed across publications. Resolve timezone history before ranking.")
        state[account] = now.astimezone(ZoneInfo(next(iter(values)))).date()-timedelta(days=1)
    rows = [r for r in legacy if (str(r.get('account_id')), date.fromisoformat(str(r['date']))) not in seen] + decoded
    if len(rows) > MAX_ROWS:
        raise ValueError("The angle row budget was exceeded; narrow the selected history.")
    identities = defaultdict(set)
    for row in rows:
        identities[str(row.get('ad_id'))].add(str(row.get('account_id')))
    if any(len(v) != 1 for v in identities.values()):
        raise ValueError("An ad identifier belongs to multiple accounts. Resolve the identity conflict.")
    return rows, state


def analyze(rows, tags, start, end, completed, history_start, floor, min_results=5):
    start, end = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    if type(min_results) is not int or min_results < 1:
        raise ValueError("The result evidence floor must be a positive integer.")
    floor = number(floor)
    floor = floor if floor is not None and floor > 0 else None
    tagmap = {(str(t['account_id']), str(t['ad_id'])): t.get('message_family') for t in tags}
    grouped = defaultdict(list)
    for r in rows:
        if not r.get('account_id') or not r.get('ad_id'):
            raise ValueError("An ad is missing its account or ad identifier. Repair the source rows before ranking families.")
        grouped[(str(r['account_id']), str(r['ad_id']))].append(r)
    ads = []
    currencies = {r.get('currency') for r in rows if start <= date.fromisoformat(str(r['date'])) <= end}
    currencies.update(receipt['currency'] for (account, day), receipt in getattr(completed, 'receipts', {}).items() if start <= day <= end)
    currency_ok = len(currencies) == 1 and None not in currencies and '' not in currencies
    currency = next(iter(currencies)) if currency_ok else None
    for (account, aid), records in grouped.items():
        daily = {}
        for r in records:
            day = date.fromisoformat(str(r['date']))
            if day in daily:
                raise ValueError("Duplicate ad days were returned. Repair duplicate warehouse rows before ranking families.")
            daily[day] = r
        last = completed.get(account)
        # Historical observations do not depend on a fresh fatigue report.
        receipts = getattr(completed, 'receipts', {})
        for (covered_account, day), receipt in receipts.items():
            if covered_account == account and day not in daily:
                daily[day] = dict(date=str(day), account_id=account, ad_id=aid,
                                  spend=0, results=0, impressions=0, currency=receipt['currency'],
                                  publication=receipt, evidence_basis='absent from complete delivering-ad snapshot')
        positive = sorted(d for d, r in daily.items() if number(r.get('impressions')) is not None and number(r.get('impressions')) > 0)
        live = None
        if last in daily:
            impression = number(daily[last].get('impressions'))
            live = impression > 0 if impression is not None else None
        span = (positive[-1] - positive[0]).days + 1 if positive else None
        gaps = None
        if positive:
            inner = [positive[0] + timedelta(days=i) for i in range(span)]
            gaps = ('delivery gap observed; delivery resumed' if any(number(daily.get(d, {}).get('impressions')) == 0 for d in inner)
                    else 'continuity unknown; daily evidence is missing' if any(number(daily.get(d, {}).get('impressions')) is None for d in inner)
                    else 'delivery observed every day in this span')
        window = [start + timedelta(days=i) for i in range((end-start).days+1)]
        selected = [daily[d] for d in window if d in daily]
        if not selected:
            continue
        def total(field):
            # Round 34: the completed-day RECEIPT decides whether this window
            # is closed. It used to fall back to the wall clock when an
            # account had no receipt, which turned an absence into an
            # assumption on a delay: for two days after the window the
            # figures correctly read unavailable, and on the third day the
            # clock quietly made them appear without any evidence having
            # arrived. Nobody would catch that, because it looks exactly
            # like the data finally landing.
            #
            # The reason string below already says what this means, and it
            # has always been the intended answer: 'Selected window coverage
            # is incomplete or its account timezone is unavailable.'
            values = [number(daily.get(d, {}).get(field)) for d in window]
            covered = last is not None and end <= last
            return sum(values) if all(v is not None for v in values) and covered and (field != 'spend' or currency_ok) else None
        spend, results = total('spend'), total('results')
        cost = spend / results if spend is not None and results is not None and results > 0 else None
        reason = ('Currency is missing or mixed; select one account currency before ranking.' if not currency_ok else 'Selected window coverage is incomplete or its account timezone is unavailable.' if spend is None or results is None
                  else 'Set a positive spend evidence floor before ranking.' if floor is None
                  else 'not enough spend to judge' if spend < floor
                  else 'No positive results; cost per result is undefined.' if results == 0
                  else f'Not enough results to judge; requires at least {min_results} results.' if results < min_results else None)
        ads.append(dict(account_id=account, ad_id=aid, name=records[-1].get('ad_name') or aid,
                        family=tagmap.get((account, aid)), spend=spend, results=results, cost=cost,
                        reason=reason, live=live, span=span, gaps=gaps,
                        first=str(positive[0]) if positive else None, last=str(positive[-1]) if positive else None,
                        delivery_days=len(positive) if positive else None,
                        completed_day=str(last) if last else None, history_start=str(history_start),
                        floor=floor, min_results=min_results, currency=currency, expected_days=len(window), observed_days=len(selected),
                        daily_evidence=selected))
    families = []
    for family in sorted({a['family'] for a in ads if a['family']}):
        members = [a for a in ads if a['family'] == family]
        def aggregate(field):
            values = [a[field] for a in members]
            return sum(values) if all(v is not None for v in values) else None
        spend, results = aggregate('spend'), aggregate('results')
        cost = spend/results if spend is not None and results is not None and results > 0 else None
        reason = ('Currency is missing or mixed; select one account currency before ranking.' if not currency_ok else 'Selected window coverage is incomplete.' if spend is None or results is None
                  else 'Set a positive spend evidence floor before ranking.' if floor is None
                  else 'not enough spend to judge' if spend < floor
                  else 'No positive results; cost per result is undefined.' if results == 0
                  else f'Not enough results to judge; requires at least {min_results} results.' if results < min_results else None)
        live = [a for a in members if a['live'] is True]
        spread = None
        spread_reason = f'At least two live variants must each clear the spend floor and {min_results}-result floor with complete results.'
        if any(a['live'] is None for a in members):
            spread_reason = 'Current delivery is unknown for one or more variants.'
        elif len(live) >= 2 and all(a['reason'] is None for a in live):
            spread = [min(a['cost'] for a in live), max(a['cost'] for a in live)]
            spread_reason = None
        families.append(dict(family=family, spend=spend, results=results, cost=cost, reason=reason,
                             ads=len(members), live=None if any(a['live'] is None for a in members) else len(live),
                             oldest=max((a['span'] for a in live if a['span'] is not None), default=None),
                             spread=spread, spread_reason=spread_reason, members=members))
    families.sort(key=lambda f: (f['reason'] is not None, f['cost'] if f['reason'] is None else 0, f['family']))
    return {'ads': ads, 'families': families, 'floor': floor, 'min_results': min_results, 'start': str(start), 'end': str(end), 'currency': currency}


def evidence(data):
    return '<details><summary>Open arithmetic and evidence</summary><pre style="white-space:pre-wrap">' + html.escape(json.dumps(data, indent=2, default=str)) + '</pre></details>'


def display(value, money=False):
    return 'Unavailable' if value is None else (f'{value:,.2f}' if money else f'{value:,}')


def render(model):
    out = '<section class="card"><h2>Message families</h2><p>Human assigned angles · ' + model['start'] + ' to ' + model['end'] + '</p>'
    out += '<p>Spend floor per family and per live variant: ' + display(model['floor'], True) + ' (' + html.escape(model['currency'] or 'currency unavailable') + '). Cost per result = total spend ÷ total results. Ranking also requires at least ' + str(model['min_results']) + ' results per family and per live variant. This is a screening rule, not statistical significance. Untagged ads are excluded from family rankings.</p>'
    out += '<p>Longevity describes observed delivery, not profitability. History is bounded; the first observed day may not be the launch date. A zero impression day proves a delivery gap, not a platform pause.</p>'
    rank = 0
    for f in model['families']:
        if f['reason'] is None:
            rank += 1
        heading = (str(rank) + '. ' if f['reason'] is None else '') + f['family']
        out += '<article class="card"><h3>' + html.escape(heading) + '</h3><p>' + html.escape(f['reason'] or ('Cost per result ' + display(f['cost'], True))) + '</p>'
        out += '<p>Spend ' + display(f['spend'], True) + ' · Results ' + display(f['results']) + ' · Ads ' + str(f['ads']) + ' · Live ' + display(f['live']) + ' · Oldest still delivering: ' + display(f['oldest']) + ' observed span days</p>'
        out += '<p>Live variant cost range: ' + (display(f['spread'][0], True) + ' to ' + display(f['spread'][1], True) if f['spread'] else html.escape(f['spread_reason'])) + '</p>'
        out += evidence({'floor': model['floor'], 'min_results': model['min_results'], 'window': [model['start'], model['end']], **f}) + '</article>'
    if not model['families']:
        out += '<p>No assigned families in this window. Assign a family from a creative card.</p>'
    out += '<p>' + str(sum(a['family'] is None for a in model['ads'])) + ' untagged ads in this window.</p></section>'
    return out


def card(ad, slug, csrf, names, show_longevity=True):
    esc = lambda x: html.escape(str(x), quote=True)
    badge = '<p>Message family: ' + esc(ad['family'] or 'UNTAGGED') + '</p>'
    if show_longevity:
        state = 'still delivering' if ad['live'] is True else 'no delivery on the last completed account day' if ad['live'] is False else 'current delivery unavailable; refresh the account report'
        badge += '<p>Days live: ' + display(ad['delivery_days']) + ' observed delivery days · ' + display(ad['span']) + ' day first-to-last span · ' + state + '</p>'
        badge += '<p>Observed history from ' + esc(ad['history_start']) + '; launch date is not established.</p>'
        if ad['gaps']:
            badge += '<p>' + esc(ad['gaps']) + '</p>'
    form = ''
    if csrf:
        lid = 'families-' + key(ad['account_id'], ad['ad_id'])
        form = (f"<form method='post' action='/c/{esc(slug)}/creative-family'>"
                f"<input type='hidden' name='t' value='{esc(csrf)}'>"
                f"<input type='hidden' name='account_id' value='{esc(ad['account_id'])}'>"
                f"<input type='hidden' name='ad_id' value='{esc(ad['ad_id'])}'>"
                f"<label>Message family <input name='message_family' maxlength='120' list='{lid}' value='{esc(ad['family'] or '')}'></label>"
                f"<datalist id='{lid}'>" + ''.join(f"<option value='{esc(n)}'></option>" for n in names) + '</datalist>'
                '<p>Choose an existing family or enter a new one. Clear the field to leave this ad untagged.</p><button class="btn">Save family</button></form>')
    return badge, evidence(ad) + form
