"""Same-window query/keyword evidence. No ad mutations or inferred attribution."""
import csv
import io
import math
import re
from datetime import date
from decimal import Decimal, InvalidOperation


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def decimal_metric(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n >= 0 else None
    except (ValueError, InvalidOperation):
        return None


def cost_micros(row):
    """Retain integer API money; incompatible legacy values invalidate the row."""
    cost = decimal_metric(row.get('cost'))
    if 'cost' in row and cost is None:
        return None
    if 'costMicros' in row:
        micros = decimal_metric(row['costMicros'])
        if micros is None or micros != micros.to_integral_value():
            return None
        if cost is not None and abs(cost - micros/1000000) > Decimal('.000001'):
            return None
        return int(micros)
    if cost is None:
        return None
    micros = cost*1000000
    return int(micros) if micros == micros.to_integral_value() else None


def metrics(row):
    m = row.get('metrics') or {}
    def field(key, integer=False):
        # Requested proto scalar fields omitted by Google carry their zero default.
        # Explicit null, malformed, negative or nonfinite values are NOT that default.
        n = decimal_metric(m.get(key, 0))
        if n is None or (integer and n != n.to_integral_value()):
            raise ValueError('Invalid Google metric: '+key)
        return n
    cost = field('costMicros', True)
    return {'costMicros':str(int(cost)), 'cost':float(cost/1000000),
            'conversions':float(field('conversions')), 'conversionValue':float(field('conversionsValue')),
            'clicks':int(field('clicks', True))}


def read_bundle(read, start, end, groups=None):
    """Keep a base query read: keyword segments can omit non-keyword traffic."""
    start, end = str(date.fromisoformat(str(start))), str(date.fromisoformat(str(end)))
    if start > end:
        raise ValueError('Date window is reversed.')
    scope = ''
    if groups:
        if not all(re.fullmatch(r'[0-9]+', str(g)) for g in groups):
            raise ValueError('Invalid ad group.')
        scope = ' AND ad_group.id IN (' + ','.join(sorted(set(map(str, groups)))) + ')'
    where = f" WHERE segments.date BETWEEN '{start}' AND '{end}'" + scope
    common = 'campaign.id, campaign.name, ad_group.id, ad_group.name, '
    counts = 'metrics.cost_micros, metrics.clicks, metrics.conversions, metrics.conversions_value'
    terms_query = common + 'search_term_view.search_term, ' + counts
    base = read('SELECT ' + terms_query + ' FROM search_term_view' + where + ' LIMIT 5001')
    mapped, mapping_error = [], ''
    try:
        mapped = read('SELECT ' + terms_query + ', segments.keyword.ad_group_criterion, '
                      'segments.keyword.info.text, segments.keyword.info.match_type '
                      'FROM search_term_view' + where + ' LIMIT 5001')
    except Exception as exc:
        mapping_error = 'Keyword linkage unavailable: ' + type(exc).__name__
    keywords, keyword_error = [], ''
    try:
        keywords = read('SELECT ' + common + 'ad_group_criterion.resource_name, '
                        'ad_group_criterion.criterion_id, ad_group_criterion.status, '
                        'ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, '
                        'ad_group_criterion.quality_info.quality_score, ' + counts +
                        ' FROM keyword_view' + where +
                        ' AND ad_group_criterion.negative = FALSE LIMIT 5001')
    except Exception as exc:
        keyword_error = 'Keyword totals unavailable: ' + type(exc).__name__
    terms, lookup = [], {}
    for r in base[:5000]:
        g, c = r.get('adGroup') or {}, r.get('campaign') or {}
        t = dict(metrics(r), term=(r.get('searchTermView') or {}).get('searchTerm', ''),
                 adGroupId=str(g.get('id') or ''), ad_group=g.get('name', ''),
                 campaignId=str(c.get('id') or ''), campaign=c.get('name', ''), keywordLinks=[])
        key = (t['adGroupId'], t['term'])
        if key in lookup:
            raise ValueError('Duplicate base query grain.')
        terms.append(t); lookup[key] = t
    totals = {}
    for r in keywords[:5000]:
        k, g, c = r.get('adGroupCriterion') or {}, r.get('adGroup') or {}, r.get('campaign') or {}
        ref = k.get('resourceName')
        if not ref:
            continue
        if ref in totals:
            raise ValueError('Duplicate keyword resource.')
        info = k.get('keyword') or {}
        totals[ref] = dict(metrics(r), keywordRef=ref, id=str(k.get('criterionId') or ''),
                           keyword=info.get('text') or '', matchType=info.get('matchType') or '',
                           status=k.get('status') or '', adGroupId=str(g.get('id') or ''),
                           ad_group=g.get('name') or '', campaignId=str(c.get('id') or ''),
                           campaign=c.get('name') or '', qualityScore=(k.get('qualityInfo') or {}).get('qualityScore'),
                           terms=[])
    mapped_seen = set()
    for r in mapped[:5000]:
        k = (r.get('segments') or {}).get('keyword') or {}
        ref = k.get('adGroupCriterion')
        if not ref:
            continue
        term = (r.get('searchTermView') or {}).get('searchTerm') or ''
        key = (str((r.get('adGroup') or {}).get('id') or ''), term)
        if (key, ref) in mapped_seen:
            raise ValueError('Duplicate keyword/query segment.')
        mapped_seen.add((key, ref))
        link = dict(metrics(r), keywordRef=ref, keyword=(k.get('info') or {}).get('text') or '',
                    matchType=(k.get('info') or {}).get('matchType') or '', term=term)
        if key in lookup:
            lookup[key]['keywordLinks'].append(link)
        if ref in totals:
            totals[ref]['terms'].append(dict(link, id=key[0]+':'+term))
    capped = any(len(rows) > 5000 for rows in (base, mapped, keywords))
    for k in totals.values():
        k['decision'] = diagnose(k, capped or bool(mapping_error))
    for t in terms:
        t['linkageState'] = ('unavailable' if mapping_error else 'mapped' if t['keywordLinks'] else 'not_reported')
        for link in t['keywordLinks']:
            k = totals.get(link['keywordRef'])
            link['keywordTotals'] = {key: k[key] for key in ('cost','conversions','conversionValue','clicks','qualityScore','decision')} if k else None
    return {'state':'partial' if capped or mapping_error or keyword_error else 'complete',
            'terms':terms, 'keywords':list(totals.values()), 'capped':capped,
            'mappingError':mapping_error, 'keywordError':keyword_error,
            'coverageNote':'Google can omit search terms. Keyword totals are independent; visible queries are not the full keyword.',
            'source':{'start':start, 'end':end}}


def diagnose(keyword, capped=False, selected=None):
    """Exact-money historical subtraction; incomplete evidence never unlocks it."""
    micros, conv = cost_micros(keyword), decimal_metric(keyword.get('conversions'))
    terms = keyword.get('terms') or []
    known = [(t, cost_micros(t), decimal_metric(t.get('conversions'))) for t in terms]
    complete = all(m is not None and v is not None for _, m, v in known)
    ids = [t['id'] for t in terms if t.get('id')]
    duplicates = len(ids) != len(set(ids))
    visible = sum(m for _,m,_ in known if m is not None)
    query_conv = sum((v for _,_,v in known if v is not None), Decimal(0))
    chosen = [(t,m) for t,m,v in known if v == 0 and m is not None and m > 0
              and (selected is None or t.get('id') in selected)]
    excluded = sum(m for _,m in chosen)
    consistent = (complete and not duplicates and micros is not None and conv is not None
                  and visible <= micros and query_conv <= conv + Decimal('.000000001'))
    usable = consistent and not capped
    cost = Decimal(micros)/1000000 if micros is not None else None
    cpa = cost/conv if cost is not None and conv is not None and conv > 0 else None
    scenario = (Decimal(micros-excluded)/1000000)/conv if usable and conv > 0 else None
    return {'recommendation':'Review keyword and query mix' if conv and excluded else 'Investigate before changing',
            'cpa':float(cpa) if cpa is not None else None,
            'zeroConversionQuerySpend':float(Decimal(excluded)/1000000) if consistent else None,
            'queryCount':len(chosen), 'historicalRemainderCPA':float(scenario) if scenario is not None else None,
            'unreportedQuerySpend':float(Decimal(micros-visible)/1000000) if usable else None,
            'coverage':'inconsistent' if not consistent else 'capped' if capped else 'reported_queries_only',
            'calculationState':'ready' if usable else 'withheld',
            'keywordCostMicros':str(micros) if micros is not None else None,
            'conversionsDecimal':format(conv,'f') if conv is not None else None,
            'why':'Review business fit, conversion lag, value, quality and competition alongside the query mix. Conversions alone do not prove profitability. Incomplete, duplicate or unreconciled query evidence withholds the remainder scenario.',
            'scenarioNote':'Historical arithmetic only: subtract these reported zero-conversion query costs while holding recorded conversions fixed. This is not a forecast or approval to exclude them.'}


AUCTION_FIELDS = ('impression_share','overlap_rate','position_above_rate','top_of_page_rate',
                  'absolute_top_of_page_rate','outranking_share')


def parse_auction_csv(value):
    """Normalized export, explicitly attested to a scope/window by its importer."""
    if not isinstance(value, str) or len(value.encode()) > 100000:
        raise ValueError('Use a CSV smaller than 100 KB.')
    reader = csv.DictReader(io.StringIO(value.lstrip('\ufeff')))
    if not {'domain','period',*AUCTION_FIELDS}.issubset(reader.fieldnames or []):
        raise ValueError('CSV requires domain, period and the six metric headers from the template.')
    rows, seen = [], set()
    for r in reader:
        if None in r or any(r.get(field) is None for field in ('period','domain',*AUCTION_FIELDS)):
            raise ValueError('Every CSV row must have the same columns as its header.')
        period, domain = r['period'].strip(), r['domain'].strip().lower()
        if period not in ('current','previous') or not re.fullmatch(r'[a-z0-9.-]{1,253}|you',domain):
            raise ValueError('Use current/previous and a domain or you for each row.')
        if (period,domain) in seen:
            raise ValueError('Duplicate domain in one period.')
        seen.add((period,domain))
        out = {'domain':domain,'period':period}
        for field in AUCTION_FIELDS:
            raw = (r[field] or '').strip()
            if raw in ('','--','—'):
                out[field] = None; continue
            bound = 'lt' if raw.startswith('<') else 'gt' if raw.startswith('>') else 'exact'
            text = raw.lstrip('<> ').rstrip('%').strip()
            n = number(text)
            if n is not None and raw.endswith('%'): n /= 100
            if n is None or not 0 <= n <= 1:
                raise ValueError('Auction values must be 0..1 or percentages, not spend estimates.')
            out[field] = {'value':n,'bound':bound}
        rows.append(out)
        if len(rows) > 200:
            raise ValueError('Maximum 200 rows.')
    if not rows:
        raise ValueError('No auction rows found.')
    return rows
