"""Round 302 (TapClicks P1a.2): an agency's custom connectors, kept per agency.

  orgs/<oid>/custom_connectors/<id>   {name, color, source, mapping
                                       {columns [{header, role, label,
                                       metric_type, aggregation, slot}],
                                       currency}, last_load, created_by,
                                       created_at, updated_by, updated_at}
  orgs/<oid>/report_custom_meta/custom_connectors   {count}

A connector's id is its key in the shared custom_connector_rows table, so
it is made here once and never changes. A saved column keeps its slot for
good: a later mapping may relabel a column or add one, but never moves an
existing column to another slot or another role family, so rows already
loaded keep their meaning. Nothing here loads or deletes data.
"""
from __future__ import annotations

import datetime as dt
import re
import secrets

try:
    from . import atomic_store as A
except ImportError:
    import atomic_store as A

from src import custom_connector as cc

COLLECTION = "custom_connectors"
META = "report_custom_meta"
MAX_CONNECTORS = 50
SOURCES = ("upload", "link")
COLORS = ("slate", "blue", "teal", "green", "amber", "orange", "red", "pink", "violet")
ID_RE = re.compile(r"^cc[0-9a-f]{10}$")


class Invalid(ValueError):
    """A plain sentence for the person saving."""


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _col(host, oid):
    return host._orgs_db().document(oid).collection(COLLECTION)  # noqa: SLF001


def _count_ref(host, oid):
    return host._orgs_db().document(oid).collection(META).document(COLLECTION)  # noqa: SLF001


def clean_name(value):
    name = " ".join(str(value or "").split())[:60]
    if not name:
        raise Invalid("Name the connector.")
    return name


def mapping_to_doc(m: cc.Mapping) -> dict:
    return {"currency": m.currency or "",
            "columns": [{"header": c.header, "role": c.role, "label": c.label or c.header,
                         "metric_type": c.metric_type, "aggregation": c.aggregation, "slot": c.slot}
                        for c in m.columns]}


def mapping_from_doc(cid, doc) -> cc.Mapping:
    doc = doc if isinstance(doc, dict) else {}  # round 314 (R314-T8): a mapping that is not a document
    cols = []
    for c in doc.get("columns") or []:
        if not isinstance(c, dict):
            continue
        cols.append(cc.Column(str(c.get("header") or ""), str(c.get("role") or ""),
                              label=str(c.get("label") or ""),
                              metric_type=str(c.get("metric_type") or "number"),
                              aggregation=str(c.get("aggregation") or "sum"),
                              slot=str(c.get("slot") or "")))
    return cc.Mapping(cid, cols, currency=str(doc.get("currency") or ""))


def _family(role):
    return "t" if role == "text" else "m" if role == "metric" else ""


def merge_mapping(cid, old_doc, new: cc.Mapping) -> cc.Mapping:
    """Keep every saved column's slot; refuse a saved column that changes
    role family (text to metric or back) or is dropped from the mapping."""
    old = mapping_from_doc(cid, old_doc) if old_doc else None
    held = {c.header: c for c in (old.columns if old else []) if c.slot}
    seen = {c.header for c in new.columns}
    for h, c in held.items():
        if h not in seen:
            raise Invalid(f"{h} already holds loaded data, so it stays in the mapping. "
                          "Set it to leave out instead.")
    ignored_now = {c.header for c in new.columns if c.role == "ignore"}
    claimable = {w.slot: h for h, w in held.items() if h in ignored_now}
    # A renamed column: a new header may take over the slot of a saved
    # column it replaces, when that column is now ignored and of the same
    # kind, so the metric's history stays in one slot.
    claims = {}
    for c in new.columns:
        if c.header not in held and c.slot in claimable and c.slot not in claims.values() \
                and _family(c.role) == c.slot[0]:
            claims[c.header] = c.slot
    claimed = set(claims.values())
    for c in new.columns:
        was = held.get(c.header)
        c.slot = ""
        if was is None:
            c.slot = claims.get(c.header, "")
            continue
        family = was.slot[0]  # t or m: what the loaded rows hold for good
        if c.role == "ignore":
            c.slot = "" if was.slot in claimed else was.slot  # reserved unless taken over
            continue
        if _family(c.role) != family:
            raise Invalid(f"{c.header} already holds loaded data as "
                          f"{'text' if family == 't' else 'a metric'}, so it cannot change to "
                          f"{'text' if c.role == 'text' else 'a metric' if c.role == 'metric' else 'that role'}.")
        c.slot = was.slot
    reserved = {c.slot for c in held.values()}
    taken = {c.slot for c in new.columns if c.slot}
    # New columns never take a slot an ignored saved column still holds.
    for c in new.columns:
        if c.slot or c.role not in ("text", "metric"):
            continue
        pool = (f"t{i}" for i in range(1, cc.TEXT_SLOTS + 1)) if c.role == "text" else (
            f"m{i}" for i in range(1, cc.METRIC_SLOTS + 1))
        for s in pool:
            if s not in reserved and s not in taken:
                c.slot = s
                taken.add(s)
                break
        if not c.slot:
            raise Invalid("This connector has no room left for another column of that kind.")
    probs = cc.validate_mapping(new)
    if probs:
        raise Invalid(" ".join(probs))
    return new


def list_connectors(host, oid, with_mapping=False):
    out = []
    for snap in _col(host, oid).stream():
        cid, body = str(getattr(snap, "id", "") or ""), snap.to_dict() or {}
        if not ID_RE.fullmatch(cid):
            continue
        out.append({"id": cid, "name": str(body.get("name") or "Custom connector"),
                    "color": body.get("color") if body.get("color") in COLORS else "slate",
                    "source": body.get("source") if body.get("source") in SOURCES else "upload",
                    "mapped": bool((body.get("mapping") or {}).get("columns")),
                    "last_load": body.get("last_load") or None,
                    "updated_at": str(body.get("updated_at") or body.get("created_at") or "")})
        if with_mapping:  # round 314: the report builder's catalog, from this same read
            out[-1]["mapping"] = body.get("mapping") if isinstance(body.get("mapping"), dict) else {}
    out.sort(key=lambda c: c["name"].lower())
    return out


def get_connector(host, oid, cid):
    if not ID_RE.fullmatch(str(cid or "")):
        raise LookupError("That connector is no longer here.")
    snap = _col(host, oid).document(cid).get()
    if not snap.exists:
        raise LookupError("That connector is no longer here.")
    body = snap.to_dict() or {}
    return {"id": cid, **body, "mapping_obj": mapping_from_doc(cid, body.get("mapping"))}


def create_connector(host, oid, name, color, source, actor):
    name = clean_name(name)
    if color not in COLORS:
        raise Invalid("Pick a color.")
    if source not in SOURCES:
        raise Invalid("Pick how the data arrives.")
    others = list_connectors(host, oid)
    same = [o for o in others if o["name"].lower() == name.lower()]
    if same:
        raise Invalid(f"Your agency already has a connector named {same[0]['name']}.")
    held = len(others)

    def take(old):
        n = old.get("count") if isinstance(old, dict) and type(old.get("count")) is int else held
        n = max(n, held)
        if n >= MAX_CONNECTORS:
            raise Invalid(f"An agency keeps at most {MAX_CONNECTORS} custom connectors.")
        return {"count": n + 1}, n + 1
    A.change(_count_ref(host, oid), take)
    cid = "cc" + secrets.token_hex(5)
    stamp = now_iso()
    body = {"name": name, "color": color, "source": source, "mapping": {}, "last_load": None,
            "created_by": actor, "created_at": stamp, "updated_by": actor, "updated_at": stamp}
    try:
        _col(host, oid).document(cid).create(body)
    except Exception:
        def give(old):
            n = old.get("count") if isinstance(old, dict) and type(old.get("count")) is int else 1
            return {"count": max(0, n - 1)}, None
        A.change(_count_ref(host, oid), give)
        raise
    return {"id": cid, **body}


def save_mapping(host, oid, cid, mapping: cc.Mapping, actor):
    if not ID_RE.fullmatch(str(cid or "")):
        raise LookupError("That connector is no longer here.")
    if mapping.connector_id != cid:
        raise Invalid("That mapping belongs to another connector.")
    out = {}

    def change(old):
        if old is None:
            raise LookupError("That connector is no longer here.")
        merged = merge_mapping(cid, old.get("mapping"), mapping)
        out["mapping"] = merged
        return dict(old, mapping=mapping_to_doc(merged), updated_by=actor, updated_at=now_iso()), None
    A.change(_col(host, oid).document(cid), change)
    return out["mapping"]


def record_load(host, oid, cid, receipt, actor, accounts=None):
    """Keep the last load's receipt (dates, rows in and out, held count).
    Round 305: a load that went in also adds the account names it carried
    to the connector's list, so the page can match them to clients without
    reading BigQuery."""
    if not ID_RE.fullmatch(str(cid or "")):
        raise LookupError("That connector is no longer here.")
    keep = {k: receipt.get(k) for k in ("mode", "covers", "inserted", "deleted", "note", "ok")}
    keep["held"] = int(receipt.get("held") or 0)
    keep["at"] = now_iso()
    keep["by"] = actor
    names = list(accounts or []) if receipt.get("ok") and int(receipt.get("inserted") or 0) > 0 else []

    def change(old):
        if old is None:
            raise LookupError("That connector is no longer here.")
        out = dict(old, last_load=keep)
        if names:
            out["accounts"] = merge_accounts(old.get("accounts"), names)
        return out, None
    A.change(_col(host, oid).document(cid), change)
    return keep


# ------------------------------------------------------------------ the card

COLOR_HEX = {"slate": "#5B6B7F", "blue": "#3F6FD8", "teal": "#1F8A8A", "green": "#3E8E4E", "amber": "#B7791F",
             "orange": "#D2691E", "red": "#C0392B", "pink": "#C2477A", "violet": "#7357C9"}
SOURCE_WORDS = {"upload": "File upload", "link": "A link to a CSV file"}


def last_load_words(last):
    """The last load in plain words, or that nothing is loaded yet."""
    if not isinstance(last, dict) or not last.get("at"):
        return "Nothing loaded yet"
    covers = last.get("covers") or [None, None]
    n = int(last.get("inserted") or 0)
    held = int(last.get("held") or 0)
    if not last.get("ok"):
        return "Last load changed nothing" + (f", {held} rows held" if held else "")
    span = (f"{covers[0]} to {covers[1]}" if covers[0] and covers[1] and covers[0] != covers[1]
            else (covers[0] or ""))
    return (f"{n:,} row{'s' if n != 1 else ''} loaded" + (f" for {span}" if span else "")
            + (f", {held} held" if held else ""))


def card(esc, *, oid, token, connectors, can_create, unreadable=False, blocked=False):
    """The Custom connectors card on the agency's Connections page: one line
    per connector and a form to add one. It reads nothing itself; the caller
    passes list_connectors, so first paint stays one store read."""
    q = esc(oid, quote=True)
    connectors = connectors or []
    if unreadable:
        rows = "<p class='ob-err'>Your custom connectors could not be read just now. Reload in a moment.</p>"
    elif connectors:
        items = "".join(
            f"<li><span class='ob-cc-dot' style='background:{COLOR_HEX.get(c['color'], COLOR_HEX['slate'])}'>"
            f"</span><a href='/org/{q}/connectors/{esc(c['id'], quote=True)}'><b>{esc(c['name'])}</b></a><small>{esc(SOURCE_WORDS.get(c['source'], ''))} &middot; "
            f"{esc(last_load_words(c.get('last_load')))}</small></li>"
            for c in connectors)
        rows = f"<ul class='ob-cc-list' data-custom-connectors>{items}</ul>"
    else:
        rows = ""
    if blocked:
        act = "<a class='ob-go' href='/trial/confirm'>Add a card to add a connector</a>"
    elif not can_create:
        act = "<p>Adding a custom connector needs Admin access in this workspace.</p>"
    elif unreadable:
        act = ""
    elif len(connectors) >= MAX_CONNECTORS:
        act = f"<p>Your agency has {MAX_CONNECTORS} custom connectors, the most it can keep.</p>"
    else:
        colors = "".join(f"<option value='{k}'>{k.capitalize()}</option>" for k in COLORS)
        act = (f"<form method='post' action='/org/{q}/connectors/new' data-turbo='false' class='ob-cc-new'>"
               f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
               "<label>Name <input type='text' name='name' maxlength='60' required "
               "placeholder='For example, Partner network'></label>"
               f"<label>Color <select name='color'>{colors}</select></label>"
               "<fieldset><legend>How the data arrives</legend>"
               "<label><input type='radio' name='source' value='upload' checked> Upload a CSV or Excel file</label>"
               "<label><input type='radio' name='source' value='link'> A link to a CSV file</label>"
               "</fieldset>"
               "<button class='ob-go' type='submit'>Add a custom connector</button></form>")
    return ("<section class='ob-conn ob-cc' data-custom-connector-card>"
            "<div class='ob-conn-head'><span class='ob-conn-tile' style='background:#5B6B7F'>+</span>"
            "<h2>Custom connectors</h2></div>"
            "<p>Any source without a built in connection: a partner&rsquo;s report, a spreadsheet export, a CSV "
            "link. Map its columns once and it reports beside your other sources.</p>"
            + rows + act + "</section>")


# ------------------------------------------------------------------ round 304: the connector page

ROLE_WORDS = {"date": "Date", "client": "Account or client", "campaign": "Campaign", "text": "Text",
              "metric": "Metric", "currency": "Currency", "ignore": "Leave out"}
TYPE_WORDS = {"number": "Number", "money": "Money", "percent": "Percent"}
AGG_WORDS = {"sum": "Adds up", "average": "Averaged", "latest": "Latest value"}
MAX_COLUMNS = 100
SAMPLE_ROWS = 200  # the mapping step reads only these, as the suggestions do
HELD_SHOWN = 50
_CUR_RE = re.compile(r"^[A-Z]{3}$")


def records_of(headers, rows):
    """read_tabular's row dicts as lists in header order. A CSV row is keyed
    by the raw header (read_tabular strips only the header list), so keys are
    stripped here the same way; cells past the header row are dropped."""
    out = []
    for r in rows:
        if isinstance(r, dict):
            d = {str(k).strip(): v for k, v in r.items() if k is not None}
            out.append([d.get(h, "") for h in headers])
        else:
            out.append(list(r))
    return out


def samples_of(headers, records, k=3, width=40):
    """Up to k non blank values per column from the first SAMPLE_ROWS rows."""
    out = [[] for _ in headers]
    for rec in records[:SAMPLE_ROWS]:
        for i in range(len(headers)):
            v = rec[i] if i < len(rec) else None
            s = "" if v is None else str(v).strip()
            if s and len(out[i]) < k and s not in out[i]:
                out[i].append(s[:width])
    return out


def prepare_mapping(cid, saved, headers, records):
    """What the mapping step shows: the saved choice for every column the
    connector already knows, a suggestion with its reason for every new one,
    and saved columns this file lacks (kept, since they may hold data).
    Returns (Mapping, notes, missing headers)."""
    from src import custom_connector_suggest as sug
    if len(headers) > MAX_COLUMNS:
        raise Invalid(f"A file can have at most {MAX_COLUMNS} columns.")
    m, notes = sug.suggest_mapping(cid, headers, records[:SAMPLE_ROWS])
    saved = saved if isinstance(saved, cc.Mapping) else None
    known = {c.header: c for c in (saved.columns if saved else [])}
    cols, why = [], []
    for c, n in zip(m.columns, notes):
        was = known.get(c.header)
        if was is not None:
            cols.append(cc.Column(was.header, was.role, label=was.label or was.header,
                                  metric_type=was.metric_type, aggregation=was.aggregation, slot=was.slot))
            why.append("Saved earlier.")
        else:
            c.slot = ""
            cols.append(c)
            why.append(n)
    have = {c.header for c in cols}
    missing = []
    for c in (saved.columns if saved else []):
        if c.header not in have:
            cols.append(cc.Column(c.header, c.role, label=c.label or c.header,
                                  metric_type=c.metric_type, aggregation=c.aggregation, slot=c.slot))
            why.append("Not in this file. It keeps its data; set it to leave out if the column is gone for good.")
            missing.append(c.header)
    currency = (saved.currency if saved and saved.currency else "") or m.currency
    return cc.Mapping(cid, cols, currency=currency), why, missing


def mapping_from_form(cid, form):
    """The mapping a person confirmed. Only the posted columns, roles from
    the fixed lists, labels cut to 60; slots are never taken from the form."""
    try:
        n = int(str(form.get("n") or "0"))
    except ValueError:
        n = -1
    if n < 1 or n > MAX_COLUMNS:
        raise Invalid("The column list did not arrive whole. Start the mapping again.")
    cols, seen = [], set()
    for i in range(n):
        header = str(form.get(f"h{i}") or "").strip()
        role = str(form.get(f"r{i}") or "")
        if not header or header in seen or len(header) > 200:
            raise Invalid("The column list did not arrive whole. Start the mapping again.")
        if role not in cc.ROLES:
            raise Invalid(f"Pick what {header} holds.")
        mt = str(form.get(f"y{i}") or "number")
        ag = str(form.get(f"a{i}") or "sum")
        if role == "metric" and (mt not in cc.METRIC_TYPES or ag not in cc.AGGREGATIONS):
            raise Invalid(f"Pick how {header} is read and added up.")
        label = " ".join(str(form.get(f"l{i}") or "").split())[:60] or header
        seen.add(header)
        cols.append(cc.Column(header, role, label=label,
                              metric_type=mt if mt in cc.METRIC_TYPES else "number",
                              aggregation=ag if ag in cc.AGGREGATIONS else "sum"))
    cur = str(form.get("cur") or "").strip().upper()
    if cur and not _CUR_RE.match(cur):
        raise Invalid("The currency must be a three letter code, for example USD.")
    return cc.Mapping(cid, cols, currency=cur)


def receipt_words(receipt):
    """One load's result in plain words."""
    if not receipt:
        return ""
    held = int(receipt.get("held") or 0)
    if not receipt.get("ok"):
        return str(receipt.get("note") or "Nothing changed.")
    n = int(receipt.get("inserted") or 0)
    gone = int(receipt.get("deleted") or 0)
    lo, hi = (receipt.get("covers") or [None, None])[:2]
    span = f" for {lo} to {hi}" if lo and hi and lo != hi else (f" for {lo}" if lo else "")
    out = f"Loaded {n:,} row{'s' if n != 1 else ''}{span}."
    if receipt.get("mode") == "replace":
        out += (f" It replaced {gone:,} older row{'s' if gone != 1 else ''} in those dates." if gone
                else " Nothing older was in those dates.")
    if held:
        out += f" {held:,} row{'s were' if held != 1 else ' was'} held and not loaded; see below."
    return out


def held_list(esc, held):
    if not held:
        return ""
    items = "".join(f"<li>Line {int(n):,}: {esc(str(why))}</li>" for n, why in held[:HELD_SHOWN])
    more = (f"<p>{len(held) - HELD_SHOWN:,} more rows were held for the same kinds of reasons.</p>"
            if len(held) > HELD_SHOWN else "")
    return f"<div class='ob-cc-held' data-held><h3>Held rows</h3><ol>{items}</ol>{more}</div>"


def _source_inputs(esc, source, *, required=True, link=""):
    req = " required" if required else ""
    if source == "link":
        return ("<label>Link to a CSV file <input type='url' name='link' maxlength='2000' inputmode='url'"
                f"{req} value='{esc(link, quote=True)}' placeholder='https://'></label>")
    return ("<label>CSV or Excel file, up to 12 MB <input type='file' name='file' "
            f"accept='.csv,.xlsx,.xlsm,text/csv'{req}></label>")


def _head(esc, conn, oid):
    q = esc(oid, quote=True)
    dot = COLOR_HEX.get(conn.get("color"), COLOR_HEX["slate"])
    return (f"<p class='ob-kicker'><a href='/org/{q}/connections'>Connections</a> &rsaquo; Custom connector</p>"
            f"<h1><span class='ob-cc-dot' style='background:{dot}'></span>{esc(str(conn.get('name') or ''))}</h1>"
            f"<p>{esc(SOURCE_WORDS.get(conn.get('source'), ''))} &middot; "
            f"{esc(last_load_words(conn.get('last_load')))}</p>")


def page(esc, *, oid, conn, token, can_load, blocked=False, msg="", tone="info", result="", held=None,
         matching=""):
    """The connector page. It reads nothing itself: one store read by the
    caller, nothing from BigQuery."""
    q, cq = esc(oid, quote=True), esc(conn["id"], quote=True)
    m = conn.get("mapping_obj")
    mapped = bool(m and m.columns)
    note = f"<p class='{'ob-err' if tone == 'bad' else 'ob-ok'}' role='status'>{esc(msg)}</p>" if msg else ""
    res = ""
    if result or held:
        res = ("<section class='ob-cc-result' data-load-result>"
               + (f"<p>{esc(result)}</p>" if result else "") + held_list(esc, held or []) + "</section>")
    if mapped:
        rows = "".join(
            f"<tr><td>{esc(c.header)}</td><td>{esc(ROLE_WORDS.get(c.role, c.role))}</td>"
            f"<td>{esc(c.label if c.role not in ('ignore',) else '')}</td>"
            f"<td>{esc(TYPE_WORDS.get(c.metric_type, '') + ', ' + AGG_WORDS.get(c.aggregation, '').lower() if c.role == 'metric' else '')}</td></tr>"
            for c in m.columns)
        cur = f"<p>Currency for money columns: {esc(m.currency)}</p>" if m.currency else ""
        summary = ("<section class='ob-cc-map' data-mapping><h2>Columns</h2><div class='ob-cc-scroll'><table>"
                   "<thead><tr><th>Column</th><th>Holds</th><th>Shown as</th><th>Read as</th></tr></thead>"
                   f"<tbody>{rows}</tbody></table></div>{cur}</section>")
    else:
        summary = ("<section class='ob-cc-map'><h2>Columns</h2><p>Not mapped yet. Upload a sample and we "
                   "suggest what each column holds, with the reason; you confirm before anything is kept.</p></section>")
    src = conn.get("source") or "upload"
    if blocked:
        act = "<a class='ob-go' href='/trial/confirm'>Add a card to load data</a>"
    elif not can_load:
        act = "<p>Loading data needs Admin access in this workspace.</p>"
    else:
        tok = f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
        map_form = (f"<form method='post' enctype='multipart/form-data' action='/org/{q}/connectors/{cq}/preview' "
                    f"data-turbo='false' class='ob-cc-form' data-map-form>{tok}"
                    f"<h2>{'Change the column mapping' if mapped else 'Map the columns'}</h2>"
                    + _source_inputs(esc, src)
                    + "<button class='ob-go' type='submit'>"
                    + ("Review columns" if mapped else "Suggest the mapping") + "</button></form>")
        if mapped:
            load_form = (f"<form method='post' enctype='multipart/form-data' action='/org/{q}/connectors/{cq}/load' "
                         f"data-turbo='false' class='ob-cc-form' data-load-form>{tok}<h2>Load data</h2>"
                         + _source_inputs(esc, src)
                         + "<fieldset><legend>How it loads</legend>"
                         "<label><input type='radio' name='mode' value='replace' checked> Replace the dates the "
                         "file covers</label><label><input type='radio' name='mode' value='append'> Add to what is "
                         "there</label></fieldset>"
                         "<p class='ob-hint'>A file whose mapped columns changed is held whole: nothing is loaded "
                         "and nothing is removed.</p>"
                         "<button class='ob-go' type='submit'>Load</button></form>")
            act = load_form + map_form
        else:
            act = map_form
    return ("<div class='ob-cc-page' data-connector-page>" + _head(esc, conn, oid) + note + res
            + summary + matching + act + "</div>")


def _select(esc, name, options, value, words):
    opts = "".join(f"<option value='{k}'{' selected' if k == value else ''}>{esc(words[k])}</option>"
                   for k in options)
    return f"<select name='{name}'>{opts}</select>"


def mapping_step(esc, *, oid, conn, token, mapping, notes, samples, missing, link="", errors=()):
    """The mapping step: each column with what we suggest it holds and why,
    a few of its values, and the choice to change it. Nothing is kept until
    the person confirms."""
    q, cq = esc(oid, quote=True), esc(conn["id"], quote=True)
    src = conn.get("source") or "upload"
    rows = []
    for i, c in enumerate(mapping.columns):
        vals = samples[i] if i < len(samples) else []
        shown = ", ".join(vals) if vals else ("Not in this file" if c.header in missing else "Blank")
        rows.append(
            f"<tr data-col='{i}'><td><b>{esc(c.header)}</b>"
            f"<input type='hidden' name='h{i}' value='{esc(c.header, quote=True)}'>"
            f"<small>{esc(shown)}</small></td>"
            f"<td>{_select(esc, f'r{i}', cc.ROLES, c.role, ROLE_WORDS)}</td>"
            f"<td><input type='text' name='l{i}' maxlength='60' value='{esc(c.label or c.header, quote=True)}' "
            f"aria-label='Shown as'></td>"
            f"<td>{_select(esc, f'y{i}', cc.METRIC_TYPES, c.metric_type, TYPE_WORDS)}"
            f"{_select(esc, f'a{i}', cc.AGGREGATIONS, c.aggregation, AGG_WORDS)}</td>"
            f"<td class='ob-cc-why'>{esc(notes[i] if i < len(notes) else '')}</td></tr>")
    errs = "".join(f"<li>{esc(e)}</li>" for e in errors)
    errs = f"<ul class='ob-err' role='alert'>{errs}</ul>" if errs else ""
    if src == "link":
        again = (f"<input type='hidden' name='link' value='{esc(link, quote=True)}'>"
                 "<label class='ob-cc-now'><input type='checkbox' name='load_now' value='1' checked> "
                 "Load this link now</label>")
    else:
        again = ("<label class='ob-cc-now'>To load now, choose the same file again (optional) "
                 "<input type='file' name='file' accept='.csv,.xlsx,.xlsm,text/csv'></label>")
    return ("<div class='ob-cc-page' data-mapping-step>" + _head(esc, conn, oid)
            + "<h2>Confirm the columns</h2><p>We read the first 200 rows and suggest what each column holds. "
            "Change anything that is wrong. A column that already holds loaded data keeps its kind for good.</p>"
            + errs
            + f"<form method='post' enctype='multipart/form-data' action='/org/{q}/connectors/{cq}/mapping' "
            f"data-turbo='false' class='ob-cc-form'>"
            f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
            f"<input type='hidden' name='n' value='{len(mapping.columns)}'>"
            "<div class='ob-cc-scroll'><table class='ob-cc-cols'><thead><tr><th>Column and values</th><th>Holds</th>"
            "<th>Shown as</th><th>Metric read as</th><th>Why</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table></div>"
            f"<label>Currency for money columns, when the file has no currency column "
            f"<input type='text' name='cur' maxlength='3' size='4' value='{esc(mapping.currency or '', quote=True)}' "
            "placeholder='USD'></label>"
            + again
            + "<button class='ob-go' type='submit'>Save the mapping</button>"
            f"<a href='/org/{q}/connectors/{cq}'>Cancel</a></form></div>")



# ------------------------------------------------------------------ round 305: matching clients

MAX_ACCOUNTS = 500
MAX_ACCOUNT_CHARS = 300_000  # all names together, so the document stays small
NOT_A_CLIENT = "-"


def _norm(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()  # assignments.norm_name


def account_names(rows):
    """The distinct account names a load carried, exactly as the rows hold them."""
    seen = {}
    for r in rows or []:
        name = r.get("account_name")
        if isinstance(name, str) and name and name not in seen:
            seen[name] = True
    return sorted(seen, key=lambda n: (n.casefold(), n))


def merge_accounts(old, new):
    """The saved list plus new names, within MAX_ACCOUNTS names and
    MAX_ACCOUNT_CHARS characters (the saved ones first, never dropped)."""
    out = [str(n) for n in (old or []) if isinstance(n, str) and n]
    have = set(out)
    size = sum(len(n) for n in out)
    for n in new or []:
        if len(out) >= MAX_ACCOUNTS:
            break
        if n and n not in have and size + len(n) <= MAX_ACCOUNT_CHARS:
            out.append(n)
            have.add(n)
            size += len(n)
    return sorted(out, key=lambda n: (n.casefold(), n))


def accounts_version(accounts):
    """A short fingerprint of the list, so a form posted against an older
    list is refused instead of matching choices to the wrong names."""
    import hashlib
    return hashlib.sha256("\n".join(accounts or []).encode("utf-8")).hexdigest()[:16]


def assign_map(value):
    """The saved choices as {name: slug or NOT_A_CLIENT}. They are kept as a
    list of pairs, so a name is never a Firestore field name."""
    out = {}
    for p in value or []:
        if isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("client"), str):
            out[p["name"]] = p["client"]
    return out


def _assign_list(m):
    return [{"name": n, "client": c} for n, c in sorted(m.items(), key=lambda x: (x[0].casefold(), x[0]))]


def match_rows(accounts, assign, all_clients, visible=None):
    """Each account name with the client it reports under: a person's choice
    first, else an exact name match over every client of the agency
    (capitals and spacing do not count), else none. A row whose client this
    person cannot see is locked and never names that client."""
    assign = assign_map(assign) if isinstance(assign, list) else (assign or {})
    by_slug = {str(c.get("slug") or ""): str(c.get("name") or c.get("slug") or "") for c in all_clients or []}
    vis = set(by_slug) if visible is None else set(visible)
    by_name = {}
    for slug, name in by_slug.items():
        by_name.setdefault(_norm(name), []).append(slug)
    choices = sorted(((sl, nm) for sl, nm in by_slug.items() if sl in vis), key=lambda x: (x[1].casefold(), x[0]))
    out = []
    for name in accounts or []:
        hits = by_name.get(_norm(name), [])
        auto = hits[0] if len(hits) == 1 else ""
        chosen = str(assign.get(name) or "")
        if chosen and chosen != NOT_A_CLIENT and chosen not in by_slug:
            chosen = ""  # a client since removed
        if chosen == NOT_A_CLIENT:
            eff, how = "", "Not a client"
        elif chosen:
            eff, how = chosen, "Chosen"
        elif auto:
            eff, how = auto, "Matched by name"
        elif len(hits) > 1:
            eff, how = "", "Several clients have this name; pick one"
        else:
            eff, how = "", "No client yet"
        locked = bool(eff and eff not in vis) or bool(chosen and chosen != NOT_A_CLIENT and chosen not in vis)
        if any(h not in vis for h in hits) and not locked:
            # A client this person cannot see has this name: clearing a choice
            # would move the name onto it, so the row stays as it is.
            locked, how = True, "A client you cannot see here has this name"
        out.append({"name": name, "auto": auto if auto in vis else "", "chosen": "" if locked else chosen,
                    "client": eff, "locked": locked,
                    "client_name": by_slug.get(eff, "") if eff in vis else "",
                    "auto_name": by_slug.get(auto, "") if auto in vis else "",
                    "how": ("Assigned to a client you cannot see here" if eff and eff not in vis
                            else how),
                    "choices": choices})
    return out


def save_assignments(host, oid, cid, picks, version, all_clients, visible, actor):
    """Keep a person's choices, by position in the saved list (the version
    must still match). Only clients this person can see; a row whose client
    this person cannot see is left as it is. "" goes back to matching by
    name. Returns (changed, skipped)."""
    if not ID_RE.fullmatch(str(cid or "")):
        raise LookupError("That connector is no longer here.")
    vis = set(visible or [])
    out = {"changed": 0, "skipped": 0}

    def change(old):
        if old is None:
            raise LookupError("That connector is no longer here.")
        names = list(old.get("accounts") or [])
        if accounts_version(names) != version:
            raise Invalid("The account list changed since this page opened. Reload and choose again.")
        cur = assign_map(old.get("assign"))
        rows = match_rows(names, cur, all_clients, vis)
        changed = skipped = 0
        for i, pick in picks.items():
            if not (0 <= i < len(rows)):
                continue
            pick = str(pick or "")
            if pick and pick != NOT_A_CLIENT and pick not in vis:
                raise Invalid("Pick a client from the list.")
            row = rows[i]
            if row["locked"]:
                skipped += 1
                continue
            name = row["name"]
            if pick:
                if cur.get(name) != pick:
                    cur[name] = pick
                    changed += 1
            elif name in cur:
                cur.pop(name)
                changed += 1
        out.update(changed=changed, skipped=skipped)
        if not changed:
            return None, None
        return dict(old, assign=_assign_list(cur), updated_by=actor, updated_at=now_iso()), None
    A.change(_col(host, oid).document(cid), change)
    return out["changed"], out["skipped"]


def picks_from_form(form, count_max=MAX_ACCOUNTS):
    try:
        n = int(str(form.get("n") or "0"))
    except ValueError:
        n = -1
    if n < 1 or n > count_max:
        raise Invalid("The account list did not arrive whole. Reload and try again.")
    return {i: str(form.get(f"c{i}") or "") for i in range(n) if f"c{i}" in form}, str(form.get("v") or "")


def matching_section(esc, *, oid, cid, token, rows, can_edit, unreadable=False, version="", full=False):
    """Accounts in this connector and the client each reports under."""
    if unreadable:
        return ("<section class='ob-cc-match' data-matching><h2>Clients</h2><p class='ob-err'>Your clients could "
                "not be read just now, so matching is not shown. Reload in a moment.</p></section>")
    if not rows:
        return ("<section class='ob-cc-match' data-matching><h2>Clients</h2><p>After a load, each account name "
                "in the file is listed here with the client it reports under.</p></section>")
    q, cq = esc(oid, quote=True), esc(cid, quote=True)
    done = sum(1 for r in rows if r["client"])
    editable = can_edit and any(not r["locked"] for r in rows)
    lines = []
    for i, r in enumerate(rows):
        if editable and not r["locked"]:
            first = "Match by name" + (f" ({esc(r['auto_name'])})" if r["auto_name"] else "")
            opts = [f"<option value=''{' selected' if not r['chosen'] else ''}>{first}</option>"]
            for slug, cname in r["choices"]:
                sel = " selected" if r["chosen"] == slug else ""
                opts.append(f"<option value='{esc(slug, quote=True)}'{sel}>{esc(cname)}</option>")
            sel = " selected" if r["chosen"] == NOT_A_CLIENT else ""
            opts.append(f"<option value='{NOT_A_CLIENT}'{sel}>Not a client</option>")
            pick = f"<select name='c{i}' aria-label='Client for {esc(r['name'], quote=True)}'>{''.join(opts)}</select>"
        else:
            pick = esc(r["client_name"] or ("Not shown" if r["locked"] else "None"))
        lines.append(f"<tr><td>{esc(r['name'])}</td><td>{pick}</td><td class='ob-cc-why'>{esc(r['how'])}</td></tr>")
    table = ("<div class='ob-cc-scroll'><table class='ob-cc-acc'><thead><tr><th>Account in the file</th>"
             "<th>Assigned client</th><th>How</th></tr></thead><tbody>" + "".join(lines) + "</tbody></table></div>")
    head = (f"<h2>Clients</h2><p>{done:,} of {len(rows):,} account name{'s' if len(rows) != 1 else ''} report under "
            "a client. A name that matches a client exactly is assigned on its own; choose for the rest.</p>")
    if full:
        head += (f"<p class='ob-hint'>This list holds the first {len(rows):,} names; names loaded after that are "
                 "not listed yet.</p>")
    if not editable:
        return f"<section class='ob-cc-match' data-matching>{head}{table}</section>"
    return (f"<section class='ob-cc-match' data-matching>{head}"
            f"<form method='post' action='/org/{q}/connectors/{cq}/clients' data-turbo='false' class='ob-cc-form'>"
            f"<input type='hidden' name='t' value='{esc(token, quote=True)}'>"
            f"<input type='hidden' name='n' value='{len(rows)}'>"
            f"<input type='hidden' name='v' value='{esc(version, quote=True)}'>{table}"
            "<button class='ob-go' type='submit'>Save the clients</button></form></section>")
