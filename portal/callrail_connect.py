"""Round 520 (CallRail round A; Jefe, Oct 24 2026: one CallRail key per
agency, poll daily). The agency's key form and the client's company picker.

Pure rendering and checks; portal/app.py holds the routes, the gate, the
secret write and the reads. The key is written to Secret Manager and never
rendered back, logged or put in an error. A company id is saved only when
it is in the list read with the agency's key at the moment of saving (never
typed). Nothing here shows calls: the Overview's Leads by type card does
(round 533, CallRail round B).

Round 533: the client's call source, "platform" (each ad platform's own
calls, the default) or "callrail" (CallRail's calls are counted and the ad
platforms' own calls are named, not counted). Only those two values.
"""
from __future__ import annotations

import html
import re

KEY_MAX = 200
_KEY_OK = re.compile(r"[A-Za-z0-9_.\-]{8,200}")
CALL_SOURCES = ("platform", "callrail")
STATUS_WORDS = {"ok": "Connected", "failed": "The key stopped working", "pick_account": "Pick the account",
                "": "Not connected"}


def secret_name(oid: str) -> str:
    """The agency's CallRail key, one secret per agency."""
    return f"callrail-key-{oid}"


def clean_key(raw) -> str:
    """The pasted key, or "" when it cannot be a CallRail key. Never echoed."""
    k = str(raw or "").strip()
    return k if _KEY_OK.fullmatch(k) else ""


def block_view(block) -> dict:
    """What the page may show about the agency's connection: never the key,
    never the secret's name."""
    b = block if isinstance(block, dict) else {}
    return {"status": str(b.get("status") or ""), "account_id": str(b.get("account_id") or ""),
            "account_name": str(b.get("account_name") or ""), "note": str(b.get("note") or ""),
            "by": str(b.get("by") or ""), "updated_at": str(b.get("updated_at") or ""),
            "accounts": [a for a in (b.get("accounts") or []) if isinstance(a, dict)][:250]}


def agency_page(oid: str, block, token: str, msg: str = "") -> str:
    e = html.escape
    v = block_view(block)
    act = f"/org/{e(oid, quote=True)}/callrail"
    tok = f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
    state = STATUS_WORDS.get(v["status"], v["status"])
    out = ["<h1>CallRail</h1>",
           f"<p class='muted'><a class='backlink' href='/org/{e(oid, quote=True)}'>&larr; clients</a></p>"]
    if msg:
        out.append(f"<p class='crm-banner'>{e(msg)}</p>")
    out.append("<div class='card'><h2 style='margin-top:0'>Your agency's CallRail key</h2>"
               "<p>One key for the whole agency. Each client then picks its own company from the list this key "
               "reads. Calls are read once a day and shown in Leads by type on each client's Overview "
               "in Leads mode, in CallRail's own column.</p>"
               f"<p><b>Status:</b> {e(state)}"
               + (f" &middot; account {e(v['account_name'] or v['account_id'])}" if v["account_id"] else "")
               + "</p>"
               + (f"<p class='muted'>{e(v['note'])}</p>" if v["status"] == "failed" and v["note"] else "")
               + f"<form method='post' action='{act}' autocomplete='off'>{tok}"
               "<input type='hidden' name='op' value='save_key'>"
               "<label for='cr-key'>Paste the key from your CallRail settings</label> "
               "<input id='cr-key' name='key' type='password' autocomplete='off' spellcheck='false' "
               f"maxlength='{KEY_MAX}' required> "
               "<button class='btn' type='submit'>Save the key</button>"
               "<p class='muted'>The key is stored encrypted and is never shown again. Saving a new key "
               "replaces the old one.</p></form></div>")
    if v["accounts"]:   # review R520-B1: whatever the status
        opts = "".join(f"<label><input type='radio' name='account_id' value='{e(a.get('id', ''), quote=True)}' "
                       f"required> {e(a.get('name') or a.get('id') or '')}</label><br>" for a in v["accounts"])
        out.append(f"<div class='card'><h2 style='margin-top:0'>Pick the account</h2>"
                   f"<p>This key reads more than one CallRail account. Pick the one that holds your clients.</p>"
                   f"<form method='post' action='{act}'>{tok}<input type='hidden' name='op' value='pick_account'>"
                   f"{opts}<button class='btn' type='submit'>Use this account</button></form></div>")
    return "".join(out)


def call_source(block) -> str:
    """The client's call source: "callrail" only when saved as exactly that."""
    b = block if isinstance(block, dict) else {}
    return "callrail" if b.get("call_source") == "callrail" else "platform"


def call_source_form(slug: str, block, token: str) -> str:
    """Round 533: the small choice of where the client's calls are counted."""
    e = html.escape
    cur = call_source(block)
    act = f"/c/{e(slug, quote=True)}/callrail"
    opts = (("platform", "Each ad platform (default). Google Ads and Microsoft Ads count their own calls."),
            ("callrail", "CallRail. Its calls are counted in its own column, and Google Ads' and Microsoft "
                         "Ads' own calls are named, not counted."))
    radios = "".join(f"<label><input type='radio' name='call_source' value='{v}'"
                     f"{' checked' if v == cur else ''} required> {e(t)}</label><br>" for v, t in opts)
    return (f"<form method='post' action='{act}' class='cr-callsource'>"
            f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
            "<input type='hidden' name='op' value='call_source'>"
            f"<fieldset><legend>Call source</legend>{radios}</fieldset>"
            "<button class='btn ghost' type='submit'>Save the call source</button></form>")


SHARED_NOTE = ("CallRail is not read for this client right now: {company} is also picked for another client, "
               "so neither is read and its calls are never counted twice. Stop reading CallRail on the client "
               "it does not belong to, and the client it belongs to is read again on the next daily run. Calls "
               "read before stay.")


def client_page(slug: str, block, companies, token: str, *, agency_ok: bool, read_error: str = "",
                msg: str = "", shared: bool = False) -> str:
    """The client's CallRail company picker. `companies` is the list read
    with the agency's key just now (or None when it could not be read).
    Round 1056 (Jefe, Dec 9 2026, item 5; built as round 1053): `shared` is
    true when another client reads the same company (a pick from before
    round 1001); the daily read skips both, and this page says so in place
    of "Reading". It shows only while this client has a company turned on,
    and the held notice (cr-held) only while it is off, so the two never
    show together. The other client is never named."""
    e = html.escape
    b = block if isinstance(block, dict) else {}
    act = f"/c/{e(slug, quote=True)}/callrail"
    tok = f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
    on = b.get("enabled") is True and bool(b.get("company_id"))
    out = ["<div class='card'><h2 style='margin-top:0'>CallRail</h2>"]
    if msg:
        out.append(f"<p class='crm-banner'>{e(msg)}</p>")
    if not on and str(b.get("status") or "") == "held" and b.get("company_id"):
        # Round 1020 (Codex C1001-2): turned off because another client holds it.
        out.append(f"<p class='muted cr-held'>CallRail is not read for this client: "
                   f"{e(str(b.get('company_name') or b.get('company_id')))} is read for another client. "
                   "Pick another company, or stop it on the other client first.</p>")
    if on:
        name = str(b.get("company_name") or b.get("company_id"))
        if shared:
            # Round 1056: the company stays picked but is not read, so the
            # page never also says it is read. The other client is not named.
            out.append("<p class='crm-banner cr-shared' role='status'>" + e(SHARED_NOTE.format(company=name))
                       + f"</p><p><b>Picked:</b> {e(name)}. Not read while another client has it picked too.</p>")
        else:
            out.append(f"<p><b>Reading:</b> {e(name)}. Calls are read "
                       "once a day and shown in Leads by type on the Overview in Leads mode, in CallRail's own "
                       "column. CallRail is never the headline number.</p>")
        out.append(call_source_form(slug, b, token)
                   + f"<form method='post' action='{act}'>{tok}<input type='hidden' name='op' value='off'>"
                   "<button class='btn' type='submit'>Stop reading CallRail</button></form>")
    if not agency_ok:
        out.append("<p class='muted'>Your agency has not connected CallRail yet. An owner or admin saves the "
                   "agency's key on the agency's CallRail page first.</p></div>")
        return "".join(out)
    if companies is None:
        out.append(f"<p class='muted'>The companies could not be read from CallRail just now"
                   f"{' (' + e(read_error) + ')' if read_error else ''}. Reload to retry.</p></div>")
        return "".join(out)
    if not companies:
        out.append("<p class='muted'>The agency's key reads no companies. This was read, not assumed.</p></div>")
        return "".join(out)
    current = str(b.get("company_id") or "")
    opts = "".join(f"<option value='{e(c['id'], quote=True)}'{' selected' if c['id'] == current else ''}>"
                   f"{e(c['name'])}</option>" for c in companies)
    out.append(f"<form method='post' action='{act}'>{tok}<input type='hidden' name='op' value='pick'>"
               f"<label for='cr-company'>The company that holds this client's calls</label> "
               f"<select id='cr-company' name='company_id' required>{opts}</select> "
               "<button class='btn' type='submit'>Read this company</button></form></div>")
    return "".join(out)
