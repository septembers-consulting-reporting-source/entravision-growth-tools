"""Pacing read models. Existing verdict doctrine; no attribution or platform writes."""
import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo
try:
    import budgets, budget_reporting as reporting, client_reporting as money, dashboard
except ImportError:
    from portal import budgets, budget_reporting as reporting, client_reporting as money, dashboard

# Round 280: a Microsoft Ads plan is paced against its recorded spend too.
PLATFORMS = {'gads': 'Google Ads', 'meta': 'Meta', 'msads': 'Microsoft Ads'}


def amount_or_none(value):
    """A figure, or nothing. September records an unset budget as an empty
    string, not as null: `_pacing_block` in app.py has always treated None,
    "", "0" and "0.00" alike. Reading it as a number without that guard
    raised decimal.InvalidOperation and took the whole section down with a
    500 on the first real client that had no saved plan (2026-09-09, live).
    A figure that cannot be read is missing, and missing is never zero.

    2026-09-09, taken from the review: `Decimal("NaN")` and
    `Decimal("Infinity")` parse without raising, so a stored budget reading
    "nan" got past this guard and raised InvalidOperation on the first
    comparison instead. Only a finite number is a figure. Zero is finite and
    survives, because a plan of zero is a plan."""
    if value is None or value == '':
        return None
    try:
        out = Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def line(label, amount, spent, clock, currency, settings, *, identity, owner='', campaign_status='Unknown'):
    budget = amount_or_none(amount)
    spent = amount_or_none(spent)
    elapsed, days = clock['elapsed'], clock['dim']
    expected = budget * Decimal(elapsed) / days if budget is not None else None
    remaining = budget - spent if budget is not None and spent is not None else None
    ratio = spent / expected * 100 if spent is not None and expected and expected > 0 else None
    fulfilment = float(spent / budget * 100) if spent is not None and budget and budget > 0 else None
    word, tone = dashboard.pace_verdict(fulfilment, clock['time_used'], elapsed)
    if budget is None:
        word, tone = 'Not in the plan', 'muted'
    elif not elapsed:
        word, tone = 'Not started', 'muted'
    elif spent is None:
        word, tone = 'Data needed', 'muted'
    elif budget == 0:
        word, tone = ('Overpace', 'neg') if spent > 0 else ('Zero budget', 'muted')
    def display(value):
        converted = money.convert(value, currency, settings, clock['start'].isoformat(), clock['end'].isoformat())
        return money.format_money(converted, settings['currency'])
    def _num(value):
        # Round 23: the Overview's checkpoint needs the same converted
        # figures as numbers to total across platforms. Same conversion
        # path as display; None stays None.
        converted = money.convert(value, currency, settings, clock['start'].isoformat(), clock['end'].isoformat())
        return float(converted) if converted is not None else None
    if not elapsed and budget is not None and spent is None:
        # Round 144: a line with no completed day has spent nothing inside
        # its dates yet; its whole budget remains.
        remaining = budget
    return dict(id=identity, label=label, owner=owner, campaign_status=campaign_status,
        nums={'budget': _num(budget), 'spent': _num(spent), 'expected': _num(expected)},
        time_used=clock.get('time_used'),
        start=str(clock['start']), end=str(clock['end']), through=str(clock['through'] or ''),
        budget=display(budget), spent=display(spent) if (spent is not None or elapsed or budget is None) else 'Not started',
        expected=display(expected), remaining=display(remaining),
        daily=display(max(remaining, Decimal(0)) / clock['left'] if remaining is not None and clock['left'] else None),
        forecast=display(spent / elapsed * days if spent is not None and elapsed else None),
        ratio=f'{ratio:.1f}%' if ratio is not None else '—', status=word, tone=tone,
        progress=max(0, min(100, fulfilment or 0)), ended=clock['ended'],
        detail='Recorded spend; day and campaign completeness unverified. Forecast uses the average of completed plan days.')


def build(doc, platform, spend, *, now=None, catalog=()):
    plan0 = budgets.read_plan(doc, platform)
    if plan0.get('kind') == 'empty':
        # Round 143 (Jefe): a plan is optional. No plan set is not a problem
        # to flag, so there is nothing to pace and nothing marked missing.
        return dict(platform=platform, label=PLATFORMS[platform], account=None, campaigns=[], no_plan=True,
                    currency=money.resolve(doc)['currency'], plan=plan0, coverage='', catalog_note='')
    plan = plan0
    today = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo(plan.get('timezone') or doc.get('tz') or 'America/Los_Angeles')).date()
    plan = budgets.read_plan(doc, platform, today=today)
    account = plan.get('account') or {}
    start = dt.date.fromisoformat(str(account.get('start') or today.replace(day=1)))
    end = dt.date.fromisoformat(str(account.get('end') or dashboard.month_clock(today)['end']))
    clock = dashboard.plan_clock(start, end, today)
    settings = money.resolve(doc)
    currency = plan.get('currency') or ''
    valid = (spend.get('state') == 'ok' and spend.get('currency') == currency and spend.get('start') == start and spend.get('through') == clock['through'])
    cfg = doc.get(platform) or {}
    # Round 280 (review R280-3): Microsoft records its zone as time_zone, read
    # the way the plan was (budgets._account_timezone).
    zone = (budgets._account_timezone(doc, 'msads') if platform == 'msads' else
            cfg.get('timezone') or cfg.get('account_timezone'))
    mismatch = ((budgets.resolve_account_currency(doc, platform) or currency) != currency or
        (zone or plan.get('timezone')) != plan.get('timezone'))
    valid = valid and not mismatch
    manual = reporting.matched_manual_spend(plan, cfg.get('manual_spend_record'), clock['through']) if not mismatch else None
    total = manual if manual is not None else spend.get('total') if valid else None
    owners = (doc.get('pacing_settings') or {}).get('owners') or {}
    account_line = line('Account budget', account.get('amount'), total, clock, currency, settings,
        identity=platform + ':account', owner=owners.get(platform + ':account', ''), campaign_status='Account plan')
    if manual is not None:
        account_line['detail'] = 'Manual account spend for the exact plan period; campaign amounts remain platform records.'
    allocations = {str(a['campaign_id']): a for a in plan.get('allocations') or []}
    observed = {str(r['id']): r for r in spend.get('rows') or []} if valid else {}
    known = {str(r['id']): r for r in catalog}
    rows = []
    # Round 143 (Jefe): only what the plan funds is paced. A campaign the plan
    # does not fund is outside the stated flight; it shows only when a person
    # asks for the running catalog, marked not in the plan, never as missing.
    funded = {cid for cid, a in allocations.items() if amount_or_none(a.get('reserved') or a.get('total'))}
    for cid in sorted(funded | set(known)):
        a, c = allocations.get(cid) if cid in funded else None, known.get(cid) or observed.get(cid) or {}
        row_clock = dashboard.plan_clock(dt.date.fromisoformat(a['start']), dt.date.fromisoformat(a['end']), today) if a else clock
        value = reporting.slice_campaign_spend(spend, cid, row_clock['start'], row_clock['through']).get('spend') if valid else None
        rows.append(line(c.get('name') or (a or {}).get('name') or cid,
            (a.get('reserved') or a.get('total')) if a else None, value, row_clock, currency, settings,
            identity=platform + ':' + cid, owner=owners.get(platform + ':' + cid, ''), campaign_status=c.get('status') or 'Unknown'))
        # Round 433 review T433-4: spend is read for the account plan's dates
        # only, so a row whose own dates sit outside them says so. The
        # numbers are left as they are; nothing more is read.
        if a and budgets.outside_account(a, plan):
            rows[-1]['outside'] = budgets.PACING_OUTSIDE
    return dict(platform=platform, label=PLATFORMS[platform], account=account_line, campaigns=rows,
        currency=settings['currency'], plan=plan, coverage=spend.get('detail') or 'Source coverage unavailable',
        catalog_note='Running status requires a current catalog; Unknown is not assumed active.')


def fee(contract, spend):
    """Fee estimate only. Never an invoice or outstanding receivable."""
    kind = contract.get('model')
    if kind not in ('flat', 'percentage', 'both'):
        return None
    flat = Decimal(contract.get('flat') or '0')
    pct = Decimal(contract.get('percentage') or '0')
    if kind in ('percentage', 'both') and spend is None:
        return None
    return (flat if kind in ('flat', 'both') else Decimal(0)) + (Decimal(str(spend)) * pct / 100 if kind in ('percentage', 'both') else Decimal(0))
