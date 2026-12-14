"""Shared business context for both optimization tools. No Google Ads writes."""
import hashlib
import html
import json
import math
import time

FIELDS = {
    'company': 'Company name', 'industry': 'Target industry',
    'location': 'Target location', 'customer': 'Target customer and services',
    'target_cpa': 'Target CPA', 'max_cpc': 'Maximum acceptable CPC',
    'min_cvr': 'Minimum acceptable CVR (decimal: 0.05 = 5%)',
    'high_value_keywords': 'High-value keywords', 'negatives': 'Bad themes / negatives',
    'good_signals': 'Good signals / modifiers', 'bad_signals': 'Bad signals / patterns',
    'conversion_goal': 'Conversion goal type', 'business_model': 'Business model type',
    'exclusions': 'Services explicitly not offered',
    'approved_claims': 'Approved claims and supporting evidence',
    # Round 111: the business profile half of the brain. Every rule, finding
    # and diagnosis reads these; brand terms alone let the product flag a
    # brand search inside a non brand campaign, and the holdout fields let it
    # read a geo holdout test nothing read before.
    'goal_event': 'Goal event (the one conversion every platform should count)',
    'value_per_result': 'What one result is worth',
    'brand_terms': 'Brand terms (one per line)',
    'ad_geos': 'Cities or regions the ads run in (one per line)',
    'holdout_geos': 'Holdout cities or regions, no ads (one per line)',
    'holdout_start': 'Holdout test start date (YYYY-MM-DD)',
    # Round 363 (Meta 5, slice D): how the holdout is read. Blank or "ratio"
    # is the growth ratio every earlier test used; "synthetic control" matches
    # the ad cities with a weighted mix of the holdout cities (GeoLift style).
    'holdout_method': 'Holdout readout method (ratio or synthetic control; blank is ratio)',
    'budget_can_grow': 'Can the budget grow? (yes or no)',
    # Round 112: what the business is trying to do this quarter. The playbook
    # reads it; unset, the vertical's default goal applies.
    'growth_goal': 'Goal this quarter (acquire, profit, scale, retain, launch or awareness)',
    # Round 115 (Codex D01): Google actions are matched to the goal by exact
    # name. When the account names them differently, list them here.
    'google_goal_actions': 'Google Ads conversion actions that count as the goal (one per line; blank matches the goal by name)',
}
GROWTH_GOALS = ('acquire', 'profit', 'scale', 'retain', 'launch', 'awareness')
# Round 363: fields only a person sets; the website scan never offers them.
PERSON_ONLY = ('holdout_method',)
REQUIRED = ('company', 'industry', 'location', 'customer', 'conversion_goal', 'business_model')
NUMERIC = ('target_cpa', 'max_cpc', 'min_cvr', 'value_per_result')


def _asset_version() -> str:
    """Round 913 (speed): the portal's static asset version, so the dialog's sheet and
    script are kept a year like every other one instead of asked for on every page."""
    try:
        import workspace as _w
    except ImportError:
        from portal import workspace as _w
    return _w.ASSET_VERSION


def lines(value) -> list:
    """A one per line field as a clean list (brand terms, geos)."""
    return [x.strip() for x in str(value or '').replace(',', '\n').splitlines()
            if x.strip()][:200]

def clean(value):
    if not isinstance(value, dict):
        raise ValueError('Business context must be an object.')
    out = {}
    for key in FIELDS:
        v = value.get(key, '')
        if key in NUMERIC:
            if v is None or v == '':
                out[key] = None
                continue
            if isinstance(v, bool):
                raise ValueError(f'{FIELDS[key]} must be numeric.')
            try:
                n = float(v)
            except (TypeError, ValueError):
                raise ValueError(f'{FIELDS[key]} must be numeric.') from None
            if not math.isfinite(n) or n < 0 or (key == 'min_cvr' and n > 1):
                raise ValueError(f'{FIELDS[key]} is outside its allowed range.')
            out[key] = n
        else:
            if not isinstance(v, str) or len(v) > 6000:
                raise ValueError(f'{FIELDS[key]} must contain at most 6000 characters.')
            out[key] = v.strip()
    if out.get('holdout_start'):
        import datetime as _dt
        try:
            _dt.date.fromisoformat(out['holdout_start'])
        except ValueError:
            raise ValueError('Holdout test start date must be a real date (YYYY-MM-DD).') from None
    if out.get('holdout_method'):
        m = ' '.join(out['holdout_method'].lower().replace('_', ' ').split())
        if m not in ('ratio', 'synthetic control'):
            raise ValueError('Holdout readout method must be ratio or synthetic control.')
        out['holdout_method'] = m
    if out.get('budget_can_grow') and out['budget_can_grow'].lower() not in ('yes', 'no'):
        raise ValueError('Can the budget grow? must be yes or no.')
    if out.get('growth_goal'):
        out['growth_goal'] = out['growth_goal'].lower()
        if out['growth_goal'] not in GROWTH_GOALS:
            raise ValueError('Goal this quarter must be one of: ' + ', '.join(GROWTH_GOALS) + '.')
    return out

def read(db, slug):
    snap = db.collection('optimization_business_context').document(slug).get()
    return snap.to_dict() if snap.exists else {'version': 0, 'context': {}}


AUTOPILOT = 'September autopilot'


def cleared_fields(held):
    """Round 113 (Codex answers): fields a person left blank on purpose.
    They stay unknown: the autopilot never refills them and the profile
    never infers them, until a person fills them again."""
    value = (held or {}).get('context') or {}
    prov = (held or {}).get('provenance') or {}
    return {k for k, p in prov.items()
            if (p or {}).get('cleared') and value.get(k) in (None, '')}


def confirmed_fields(held):
    """The fields a PERSON set. Round 112: the autopilot fills empty fields and
    marks each one in `provenance`; everything else in a saved context was
    saved by a person (contexts saved before provenance existed included)."""
    value = (held or {}).get('context') or {}
    prov = (held or {}).get('provenance') or {}
    return {k: v for k, v in value.items()
            if v not in (None, '') and (prov.get(k) or {}).get('by') != 'autopilot'}


def save_auto(db, slug, fills):
    """Round 112 (Jefe: "it should be automatic including the business
    context"). Fill EMPTY fields only, each with the evidence it came from,
    as a new version signed by the autopilot. A field a person has set is
    never touched, and a person's next save confirms whatever they keep.
    Returns the saved document, or None when nothing was empty and known.

    The read and the write are one transaction, the same as a person's
    save, so a person saving at the same moment is never overwritten: one
    of the two commits first and the other re-reads it."""
    if not fills:
        return None
    ref = db.collection('optimization_business_context').document(slug)

    def apply(held):
        held = held or {'version': 0, 'context': {}}
        ctx = dict(held.get('context') or {})
        prov = dict(held.get('provenance') or {})
        changed = []
        now = time.time()
        for key, fill in fills.items():
            if key not in FIELDS or not isinstance(fill, dict):
                continue
            if ctx.get(key) not in (None, ''):
                continue
            if (prov.get(key) or {}).get('by') not in (None, 'autopilot'):
                continue  # a person set or cleared this field: never refilled
            value = fill.get('value')
            if value in (None, '', []):
                continue
            ctx[key] = value
            prov[key] = {'by': 'autopilot', 'evidence': str(fill.get('evidence') or '')[:600], 'at': now}
            changed.append(key)
        if not changed:
            return None
        version = int(held.get('version') or 0) + 1
        return {'context': clean(ctx), 'version': version, 'actor': AUTOPILOT, 'slug': slug,
                'saved_at': now, 'provenance': prov, 'auto_fields': sorted(changed)}

    try:
        from google.cloud import firestore
        transactional = firestore.transactional
    except ImportError:  # pragma: no cover - tests without the client library
        transactional = None
    if transactional is None or not hasattr(db, 'transaction'):
        snap = ref.get()
        result = apply(snap.to_dict() if getattr(snap, 'exists', False) else None)
        if result:
            ref.set(result)
            ref.collection('versions').document(str(result['version'])).set(result)
        return result

    @transactional
    def commit(tx):
        snap = ref.get(transaction=tx)
        result = apply(snap.to_dict() if snap.exists else None)
        if result:
            tx.set(ref, result)
            tx.set(ref.collection('versions').document(str(result['version'])), result)
        return result
    return commit(db.transaction())

def save(db, slug, actor, value, expected):
    # Round 85: every check on what was submitted runs before the client
    # library is touched, so a refusal is the same refusal wherever this runs.
    # The firestore import used to sit at the top and made validation depend on
    # a package being installed.
    data = clean(value)
    # clean() checked types and lengths and nothing else, so an untouched form
    # saved cleanly and moved the version to 1. The page then reported a saved
    # version while every field behind it was blank and no analysis could run.
    # A save with nothing in it is not a save.
    if not any(v not in (None, '') for v in data.values()):
        raise ValueError('Nothing was filled in, so there is no business '
                         'context to save. Fill in at least one field.')
    if type(expected) is not int or expected < 0:
        raise ValueError('Reload the business context before saving.')
    from google.cloud import firestore
    ref = db.collection('optimization_business_context').document(slug)
    @firestore.transactional
    def commit(tx):
        snapshot = ref.get(transaction=tx)
        held = snapshot.to_dict() if snapshot.exists else {}
        if held.get('version', 0) != expected:
            raise ValueError('Business context changed in another session. Reload before saving.')
        # Round 112: a person's save confirms every field they keep; a field
        # the autopilot filled and the person left unchanged becomes theirs.
        now = time.time()
        prov = {k: {'by': actor, 'at': now} for k, v in data.items() if v not in (None, '')}
        # A field that held a value and is saved blank was cleared on
        # purpose; it stays unknown instead of being refilled.
        held_ctx = held.get('context') or {}
        held_prov = held.get('provenance') or {}
        for k, v in data.items():
            if v in (None, '') and (held_ctx.get(k) not in (None, '') or (held_prov.get(k) or {}).get('cleared')):
                prov[k] = {'by': actor, 'at': now, 'cleared': True}
        result = {'context': data, 'version': expected + 1, 'actor': actor,
                  'slug': slug, 'saved_at': now, 'provenance': prov}
        tx.set(ref, result)
        tx.set(ref.collection('versions').document(str(expected + 1)), result)
        return result
    return commit(db.transaction())

def run_input(tool, held, data, source):
    """Freeze the same context version beside each distinct tool's inputs."""
    if tool not in ('congruence', 'search_terms', 'keywords', 'page_audit',
                    'context_scan'):
        raise ValueError('Unknown optimization tool.')
    context = clean(held.get('context', {}))
    missing = [FIELDS[k] for k in REQUIRED if not context[k]]
    if not held.get('version') or missing:
        raise ValueError('Save business context before analysis: ' + ', '.join(missing))
    if not isinstance(data, list) or not data:
        raise ValueError('No source rows are available for this run.')
    if not isinstance(source, dict) or not all(source.get(k) for k in ('account', 'start', 'end')):
        raise ValueError('Account and date window are required.')
    body = {'tool': tool, 'context': context, 'context_version': held['version'],
            'rows': data, 'source': source}
    body['input_hash'] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return body

def _controls(value, prov=None):
    e = html.escape
    out = []
    prov = prov or {}
    for key, label in FIELDS.items():
        held = value.get(key)
        text = '' if held is None else str(held)
        p = prov.get(key) or {}
        control = (f'<input type="number" min="0" step="any" name="{key}" '
                   f'value="{e(text)}"'
                   + (' max="1"' if key == 'min_cvr' else '') + '>'
                   if key in NUMERIC else
                   f'<textarea name="{key}" rows="2" maxlength="6000">'
                   f'{e(text)}</textarea>')
        note = (f'<small class="bc-auto">Filled by the autopilot: {e(p.get("evidence") or "from the account")}. '
                f'Saving keeps it as yours.</small>' if p.get('by') == 'autopilot' and text else
                '<small class="bc-auto">Left blank on purpose: the autopilot will not fill it.</small>'
                if p.get('cleared') and not text else '')
        out.append(f'<label class="bc-field">{e(label)}{control}{note}</label>')
    return out


def dialog(slug, held, csrf, error=''):
    """The business context, as a popup that carries what is already saved.

    Round 83 (Jefe): "the business context sohuld be a button on the top right
    ... once someone clicks on that a pop up happens that directs the user to
    fill out the informatiion. Also i noticed that the informatiion is not
    popping up."

    Both halves were true. The chip on the Optimization page did not open
    anything: it looked for the form further down the page and scrolled to it,
    and when the client had no saved context there was no form to scroll to, so
    it opened a panel whose whole content was a sentence telling you the form
    was somewhere below. On the Google Ads board there was no door to the
    context at all.

    This is the form itself, in a dialog, prefilled with the saved values, on
    every page that carries the button. Posting it goes to the same route the
    page form always used, so nothing about saving changed.
    """
    e = html.escape
    value = (held or {}).get('context') or {}
    version = int((held or {}).get('version') or 0)
    saved = sum(1 for key in FIELDS if str(value.get(key) or '').strip())
    missing = [FIELDS[k] for k in REQUIRED if not str(value.get(k) or '').strip()]
    return (
        f'<link rel="stylesheet" href="/static/business-context.css?v={_asset_version()}">'
        f'<script src="/static/business-context.js?v={_asset_version()}" defer></script>'
        f'<dialog id="context-dialog" class="bc-dialog" '
        f'data-context-empty="{0 if version else 1}" '
        f'aria-labelledby="bc-title">'
        f'<form method="dialog" class="bc-close-row">'
        f'<button class="bc-close" value="close" aria-label="Close">&times;</button>'
        f'</form>'
        f'<h2 id="bc-title">Business context</h2>'
        f'<p class="bc-lead">Every analysis on this account is read against '
        f'these fields and records the version it ran against. '
        + (f'Version {version}, {saved} of {len(FIELDS)} fields filled in.'
           if version else 'Nothing is saved yet, so no analysis can run.')
        + '</p>'
        + (f'<p class="bc-error" role="alert">{e(error)}</p>' if error else '')
        + (f'<p class="bc-missing">Still needed before an analysis will run: '
           f'{e(", ".join(missing))}.</p>' if missing else '')
        # Round 84 (Jefe): "it should have something like scan website so it
        # inputs that information with for them adn they can then edit the
        # information as they see fit." It fills the form; it never saves.
        + '<div class="bc-scan">'
        '<label class="bc-field">Your website'
        f'<input id="bc-scan-url" type="url" placeholder="https://" '
        f'value="{e(str(value.get("website") or ""))}"></label>'
        '<button type="button" class="btn ghost" id="bc-scan-run">'
        'Scan the site</button>'
        '<button type="button" class="btn ghost" id="bc-numbers-run">'
        'Read my account\u2019s own numbers</button>'
        '</div>'
        '<p class="sn-status bc-scan-status" id="bc-scan-status">Scanning '
        'fills this form in from the site and from the account. Nothing is '
        'saved until you press save, and every proposed value quotes what it '
        'came from.</p>'
        f'<form method="post" action="/c/{e(slug)}/optimize/context" '
        f'data-slug="{e(slug)}">'
        f'<input type="hidden" name="csrf" value="{e(csrf)}">'
        f'<input type="hidden" name="version" value="{version}">'
        f'<div class="bc-grid">' + ''.join(_controls(value, (held or {}).get('provenance'))) + '</div>'
        '<p class="bc-note">A blank threshold stays unknown rather than '
        'becoming a zero. A service absent from this description is not '
        'automatically excluded.</p>'
        '<div class="bc-actions">'
        '<button class="btn" type="submit">Save business context</button>'
        '<button class="btn ghost" type="button" data-close-context>Cancel</button>'
        '</div></form></dialog>')


def button(label='Business context'):
    """The door. One markup, so both pages open the same dialog."""
    return ('<button type="button" class="btn" data-open-context '
            f'title="Business context">{html.escape(label)}</button>')


def render(slug, held, csrf, error=''):
    e = html.escape
    value = held.get('context') or {}
    controls = []
    for k, label in FIELDS.items():
        v = value.get(k)
        text = '' if v is None else str(v)
        control = (f'<input type="number" min="0" step="any" name="{k}" value="{e(text)}"'
                   + (' max="1"' if k == 'min_cvr' else '') + '>' if k in NUMERIC else
                   f'<textarea name="{k}" rows="2" maxlength="6000">{e(text)}</textarea>')
        controls.append(f'<label style="display:grid;gap:6px">{e(label)}{control}</label>')
    return (f'<section class="card"><h2>Business context</h2><p>Shared by Congruence AI and Search Term Analysis. '
            f'Version {int(held.get("version", 0))}. Define what a useful customer and conversion mean before judging relevance.</p>'
            + (f'<p role="alert">{e(error)}</p>' if error else '')
            + f'<form method="post" action="/c/{e(slug)}/optimize/context">'
            f'<input type="hidden" name="csrf" value="{e(csrf)}">'
            f'<input type="hidden" name="version" value="{int(held.get("version", 0))}">'
            '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px">'
            + ''.join(controls) + '</div><p>Blank thresholds stay unknown. Services absent from this description are not automatically excluded.</p>'
            '<button class="btn" type="submit">Save business context</button></form>'
            '<p>The existing checks below are diagnostic rules. Saving context does not turn them into an AI analysis. '
            'AI results must identify the context version, source rows and landing-page evidence used.</p></section>')
