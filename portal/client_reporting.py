"""One client reporting currency and goal, shared by every authorized viewer.

Presentation conversions never mutate the ledger or native platform settings.
Cross currency amounts require a reviewed rate covering the requested dates.
"""
import copy
import datetime as dt
from decimal import Decimal, InvalidOperation
import html

try:
    from budgets import CURRENCY_SCALES
except ImportError:
    from portal.budgets import CURRENCY_SCALES

GOALS = {
    "imported_results": "Imported client results",
    "confirmed_lead": "Confirmed leads",
    "signup": "Observed signups",
    "application": "Confirmed applications",
    "approval": "Approved applications",
    "qualified_call": "Qualified calls",
    "purchase": "Purchases",
    "new_customer": "First recorded paying customers",
    "revenue": "Revenue",
}


class SettingsError(ValueError):
    pass


class SettingsConflict(RuntimeError):
    pass


def resolve(doc):
    doc = doc or {}
    raw = copy.deepcopy(doc.get("reporting") or {})
    crm = doc.get("crm") or {}
    label = (crm.get("won_label") or crm.get("label") or
             ((doc.get("report_config") or {}).get("primary_kpi") or {}).get("label") or "Confirmed results")
    native = {str((doc.get(p) or {}).get("currency") or (doc.get(p) or {}).get("customer_currency_code") or
                  (doc.get(p) or {}).get("account_currency") or "").upper() for p in ("meta", "gads")}
    native.discard("")
    default_currency = next(iter(native)) if len(native) == 1 and next(iter(native)) in CURRENCY_SCALES else "USD"
    currency = str(raw.get("currency") or default_currency).upper()
    goal = raw.get("goal") or {}
    kind = goal.get("kind") if goal.get("kind") in GOALS else "imported_results"
    return {"version": 1, "revision": raw.get("revision", 0), "currency": currency,
            "goal": {"kind": kind, "label": str(goal.get("label") or (label if kind == "imported_results" else GOALS[kind]))},
            # Round 97: the client's own outcome stages travel with the
            # settings, because the report already reads settings once and
            # authorised. A client with none resolves to an empty dict, which
            # the report renders as "not set up" rather than as zero.
            "pipeline": (doc.get("report_config") or {}).get("pipeline") or {},
            "fx_rates": raw.get("fx_rates") or {}, "currency_source": "client_setting" if raw.get("currency") else "default"}


def from_client_row(client):
    """Use the already authorized client read; do not fetch settings twice."""
    return resolve({"reporting": client.get("reporting"), "report_config": client.get("report_config"),
                    "crm": {"won_label": client.get("crm_won_label"), "label": client.get("crm_label")},
                    "meta": {"currency": client.get("meta_currency")}, "gads": {"currency": client.get("gads_currency")}})


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (ValueError, InvalidOperation):
        return None


def convert(amount, source_currency, settings, start=None, end=None):
    number = _number(amount)
    source = str(source_currency or "").upper()
    target = str((settings or {}).get("currency") or "").upper()
    if number is None or source not in CURRENCY_SCALES or target not in CURRENCY_SCALES:
        return None
    if source == target:
        return number
    entry = ((settings or {}).get("fx_rates") or {}).get(source) or {}
    rate = _number(entry.get("rate"))
    if rate is None or rate <= 0 or not str(entry.get("source") or "").strip() or entry.get("target") != target:
        return None
    try:
        lo, hi = dt.date.fromisoformat(str(start)), dt.date.fromisoformat(str(end))
        valid_lo, valid_hi = dt.date.fromisoformat(entry["start"]), dt.date.fromisoformat(entry["end"])
        if not valid_lo <= lo <= hi <= valid_hi:
            return None
    except (KeyError, ValueError, TypeError):
        return None
    return number * rate


def format_money(amount, currency):
    number = _number(amount)
    if number is None or currency not in CURRENCY_SCALES:
        return "Unavailable"
    return f"{currency} {number:,.{CURRENCY_SCALES[currency]}f}"


def validate(payload):
    currency = str(payload.get("currency") or "").upper()
    kind = str(payload.get("goal_kind") or "")
    label = str(payload.get("goal_label") or "").strip()
    if currency not in CURRENCY_SCALES:
        raise SettingsError("Choose a supported client reporting currency.")
    if kind not in GOALS:
        raise SettingsError("Choose the result you want to measure.")
    if len(label) > 80 or any(ord(c) < 32 for c in label):
        raise SettingsError("Use a goal label of at most 80 characters without control characters.")
    rates = {}
    entries = payload.get("fx_rates") or {}
    if not isinstance(entries, dict) or len(entries) > len(CURRENCY_SCALES):
        raise SettingsError("Submit one reporting rate per source currency.")
    for source, entry in entries.items():
        if not isinstance(entry, dict):
            raise SettingsError("Enter a valid reporting rate.")
        if not str(entry.get("rate") or "").strip():
            continue
        number = _number(entry.get("rate"))
        if source not in CURRENCY_SCALES or source == currency or number is None or not 0 < number <= Decimal("1000000000"):
            raise SettingsError("Reporting rates must be positive and use different source and reporting currencies.")
        try:
            start, end = dt.date.fromisoformat(entry["start"]), dt.date.fromisoformat(entry["end"])
            if end < start:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise SettingsError("Give each reporting rate valid inclusive start and end dates.")
        provenance = str(entry.get("source") or "").strip()
        if not provenance or len(provenance) > 200:
            raise SettingsError("Name the source of each reporting rate, up to 200 characters.")
        rates[source] = {"rate": str(number), "target": currency, "start": str(start), "end": str(end), "source": provenance}
    return {"version": 1, "currency": currency, "goal": {"kind": kind, "label": label or GOALS[kind]}, "fx_rates": rates}


def save(store, slug, payload, *, expected_revision, actor):
    if not actor or "@" not in actor:
        raise SettingsError("Sign in to save client reporting settings.")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise SettingsError("Reload the current settings before saving.")
    client = store.db()
    ref = client.collection(store.COLLECTION).document(slug)
    snap = ref.get(timeout=5.0, retry=None)
    if not snap.exists:
        raise SettingsError("This client does not exist.")
    current = (snap.to_dict() or {}).get("reporting") or {}
    if current.get("revision", 0) != expected_revision or not snap.update_time:
        raise SettingsConflict("These client settings changed. Your draft is preserved; reload and reconcile before saving.")
    payload = copy.deepcopy(payload)
    previous_goal = resolve(snap.to_dict() or {})["goal"]
    if payload.get("goal_kind") != previous_goal["kind"] and payload.get("goal_label") == previous_goal["label"]:
        payload["goal_label"] = ""
    if payload.get("goal_kind") == "imported_results" and not payload.get("goal_label"):
        default_doc = copy.deepcopy(snap.to_dict() or {})
        default_doc.pop("reporting", None)
        payload["goal_label"] = resolve(default_doc)["goal"]["label"]
    if payload.get("fx_rates") and payload.get("rate_target") != payload.get("currency"):
        raise SettingsError("The reporting currency changed. Review the exchange rates below for the new currency, then save again.")
    result = validate(payload)
    result.update(revision=expected_revision + 1, updated_by=actor.lower(), updated_at=dt.datetime.now(dt.timezone.utc).isoformat())
    from google.api_core.exceptions import FailedPrecondition, Conflict, NotFound
    try:
        ref.update({"reporting": result}, option=client.write_option(last_update_time=snap.update_time), timeout=5.0, retry=None)
    except (FailedPrecondition, Conflict, NotFound) as exc:
        raise SettingsConflict("The client changed during this save. Your draft is preserved; reload before saving.") from exc
    return result


def form_payload(form):
    rates = {}
    for source in CURRENCY_SCALES:
        if form.get(f"fx_{source}_rate", "").strip():
            rates[source] = {key: form.get(f"fx_{source}_{key}", "") for key in ("rate", "start", "end", "source")}
    return {"currency": form.get("currency", ""), "goal_kind": form.get("goal_kind", ""),
            "goal_label": form.get("goal_label", ""), "fx_rates": rates, "rate_target": form.get("rate_target", "")}


def render_settings(doc, action_url, *, editable=False, error="", draft=None, revision=None, saved=False, extra_fields=""):
    esc = lambda value: html.escape(str(value if value is not None else ""), quote=True)
    settings = resolve(doc)
    if draft is not None:
        settings.update(currency=draft.get("currency", ""), goal={"kind": draft.get("goal_kind"), "label": draft.get("goal_label")}, fx_rates=draft.get("fx_rates") or {})
    currency, goal = settings["currency"], settings["goal"]
    # Round 24 (v5 Settings): the prototype's Reporting preferences card.
    head = ("<section class='card' id='reporting-preferences'><h2>Reporting preferences</h2>"
            "<p class='muted'>Applies to everyone viewing this client. One client preference, shared by all viewers.</p>"
            + (f"<p role='alert'>{esc(error)}</p>" if error else "")
            + ("<p role='status'>Client reporting settings saved for every viewer.</p>" if saved else ""))
    if not editable:
        return head + f"<p>{esc(currency)} · {esc(goal['label'])}</p><p>Sign in with your agency account to edit.</p></section>"
    currencies = "".join(f"<option value='{code}'{' selected' if code == currency else ''}>{code}</option>" for code in sorted(CURRENCY_SCALES))
    goals = "".join(f"<option value='{code}'{' selected' if code == goal['kind'] else ''}>{label}</option>" for code, label in GOALS.items())
    fields = (f"<form method='post' action='{esc(action_url)}'><input type='hidden' name='revision' value='{esc(settings['revision'] if revision is None else revision)}'>"
              f"<input type='hidden' name='rate_target' value='{esc(currency)}'>"
              f"<div class='cfggrid'><label class='fld'><span>Reporting currency</span><select name='currency'>{currencies}</select></label>"
              f"<label class='fld'><span>Primary outcome</span><select name='goal_kind'>{goals}</select></label>"
              f"<label class='fld'><span>Goal label</span><input name='goal_label' maxlength='80' value='{esc(goal['label'])}' placeholder='For example, Qualified signups'></label>"
              f"{extra_fields}</div>"
              "<p class='muted'>The goal chooses the denominator and its evidence. Revenue shows MER and spend as a share of revenue. Observed signups remain labeled as browser observations.</p>")
    sources = set(settings["fx_rates"])
    for platform in ("meta", "gads"):
        block = doc.get(platform) or {}
        code = block.get("currency") or ((doc.get("budget_plans") or {}).get(platform) or {}).get("currency")
        if code in CURRENCY_SCALES:
            sources.add(code)
    # A source may first appear in the collector, so a native details control
    # exposes the remaining currencies without JavaScript or guessed rates.
    fields += ("<details class='fx-rates'><summary>Reporting exchange rates</summary><p>Only needed when a source uses another currency. Enter how much one unit of source currency is worth in the selected reporting currency, the dates covered, and the rate source. These are shared reporting rates; account settings and original amounts stay in their native currency.</p>")
    ordered = sorted(sources) + sorted(set(CURRENCY_SCALES) - sources)
    for code in ordered:
        entry = settings["fx_rates"].get(code) or {}
        fields += (f"<details{' open' if code in sources and code != currency else ''}><summary>{code} to reporting currency</summary><div class='cfggrid'>"
                   f"<label class='fld'><span>Reporting units per 1 {code}</span><input name='fx_{code}_rate' inputmode='decimal' value='{esc(entry.get('rate'))}'></label>"
                   f"<label class='fld'><span>From</span><input type='date' name='fx_{code}_start' value='{esc(entry.get('start'))}'></label>"
                   f"<label class='fld'><span>Through</span><input type='date' name='fx_{code}_end' value='{esc(entry.get('end'))}'></label>"
                   f"<label class='fld'><span>Rate source</span><input name='fx_{code}_source' maxlength='200' value='{esc(entry.get('source'))}'></label></div></details>")
    fields += "</details><div class='cfgsave'><button type='submit' class='btn'>Save client preferences</button></div></form></section>"
    return head + fields
