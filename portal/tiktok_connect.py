"""Round 535 (TikTok Ads connector round B; Jefe, Oct 22 2026: September's
own TikTok for Business developer app, read permissions first, connect
through a Business Center at the agency level, TikTok accounts count in the
fee like Meta). The agency's sign in page and the client's advertiser
chooser.

Pure rendering and checks; portal/app.py holds the routes, the gate, the
secret write and the one read (the advertiser list, read once at the sign in
and kept on the agency's record as ids and names only). The sign in's token
goes to Secret Manager under src/tiktok_api.agency_secret_name(<the agency
that started it>) and is never rendered back, logged or put in a message.

Off until the app exists: when the app's id and secret are not in Secret
Manager (tiktok_api.app_secret_names()), every TikTok page says TikTok Ads is
not set up yet and offers nothing.

TikTok's sign in address, parameter names and token answer are written from
the survey and are TO VERIFY against TikTok's own docs when the app exists.
Nothing here reads reports; the nightly read (round 536, round C) is
src/main.py run_tiktok, which marks the agency's block failed when TikTok
refuses the sign in, so this page says to sign in again.
"""
from __future__ import annotations

import hashlib
import html
import re
import secrets

AUTH_URL = "https://business-api.tiktok.com/portal/auth"   # to verify
REDIRECT_PATH = "/connect/tiktok/callback"
STATE_TTL = 1800            # seconds a started sign in may take
ADVERTISER_CAP = 500
NAME_CAP = 200
NOT_SET_UP = "TikTok Ads is not set up yet."
STATUS_WORDS = {"ok": "Connected", "": "Not connected",
                # Round 536: the nightly read found the sign in refused.
                "failed": "TikTok refused the sign in on the last read. Sign in again."}
# Org ids that tiktok_api maps to the house agency's own secret name; an
# agency's sign in is never stored under it (review R452-15).
RESERVED_ORGS = ("default", "__agency__")

_NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}")
_OID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MAC = re.compile(r"[A-Za-z0-9_\-=.]{8,200}")


def new_nonce() -> str:
    return secrets.token_urlsafe(24)


def nonce_hash(nonce: str) -> str:
    """What the server keeps of a started sign in: never the nonce itself."""
    return hashlib.sha256(str(nonce or "").encode()).hexdigest()


def make_state(oid: str, nonce: str, mac: str) -> str:
    return f"{oid}.{nonce}.{mac}"


def parse_state(raw) -> tuple[str, str, str] | None:
    """(org id, nonce, mac) of a state this portal could have made, or None."""
    parts = str(raw or "")[:400].split(".", 2)
    if len(parts) != 3:
        return None
    oid, nonce, mac = parts
    if not (_OID.fullmatch(oid) and _NONCE.fullmatch(nonce) and _MAC.fullmatch(mac)):
        return None
    return oid, nonce, mac


def authorize_url(app_id: str, state: str, base_url: str) -> str:
    import urllib.parse
    q = urllib.parse.urlencode({"app_id": app_id, "state": state, "redirect_uri": f"{base_url}{REDIRECT_PATH}"})
    return f"{AUTH_URL}?{q}"


def clean_advertisers(rows) -> list[dict]:
    """The advertiser list as the agency's record keeps it: id and name only."""
    out, seen = [], set()
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        aid = str(r.get("advertiser_id") or "")
        if not aid.isdigit() or aid in seen:
            continue
        seen.add(aid)
        out.append({"advertiser_id": aid, "name": str(r.get("name") or "")[:NAME_CAP]})
        if len(out) >= ADVERTISER_CAP:
            break
    return out


def listed(block, advertiser_id) -> dict | None:
    """The advertiser on the agency's stored list with exactly this id."""
    want = advertiser_id if isinstance(advertiser_id, str) else ""   # exactly as listed, never trimmed
    if not want.isdigit():
        return None
    b = block if isinstance(block, dict) else {}
    return next((a for a in b.get("advertisers") or [] if isinstance(a, dict) and a.get("advertiser_id") == want),
                None)


def _not_set_up() -> str:
    return (f"<div class='card'><h2 style='margin-top:0'>TikTok Ads</h2><p class='muted'>{NOT_SET_UP} "
            "Nothing can be connected until it is set up.</p></div>")


def agency_page(oid: str, block, token: str, *, configured: bool, msg: str = "") -> str:
    e = html.escape
    out = ["<h1>TikTok Ads</h1>",
           f"<p class='muted'><a class='backlink' href='/org/{e(oid, quote=True)}'>&larr; clients</a></p>"]
    if msg:
        out.append(f"<p class='crm-banner'>{e(msg)}</p>")
    if not configured:
        out.append(_not_set_up())
        return "".join(out)
    b = block if isinstance(block, dict) else {}
    status = str(b.get("status") or "")
    n = len([a for a in b.get("advertisers") or [] if isinstance(a, dict)])
    out.append("<div class='card'><h2 style='margin-top:0'>Your agency's TikTok sign in</h2>"
               "<p>Sign in with the TikTok account that manages your Business Center. Each client then picks "
               "its own advertiser from the list this sign in reads. Each night the picked advertisers are read "
               "into each client's TikTok Ads pages.</p>"
               f"<p><b>Status:</b> {e(STATUS_WORDS.get(status, status))}"
               + (f" &middot; {n} advertiser{'s' if n != 1 else ''} listed" if status == "ok" else "") + "</p>"
               f"<form method='post' action='/org/{e(oid, quote=True)}/tiktok/connect'>"
               f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
               f"<button class='btn' type='submit'>{'Sign in again' if status == 'ok' else 'Sign in with TikTok'}"
               "</button></form>"
               "<p class='muted'>The sign in is stored encrypted and is never shown.</p></div>")
    return "".join(out)


def client_page(slug: str, block, agency_block, token: str, *, configured: bool, agency_ok: bool,
                sample: bool = False, msg: str = "") -> str:
    """The client's advertiser chooser: only advertisers on the agency's
    stored list are offered (no read of TikTok here)."""
    e = html.escape
    out = ["<div class='card'><h2 style='margin-top:0'>TikTok Ads</h2>"]
    if msg:
        out.append(f"<p class='crm-banner'>{e(msg)}</p>")
    if not configured:
        out.append(f"<p class='muted'>{NOT_SET_UP} Nothing can be connected until it is set up.</p></div>")
        return "".join(out)
    if sample:
        out.append("<p class='muted'>This is a sample workspace, so it connects no TikTok advertiser.</p></div>")
        return "".join(out)
    b = block if isinstance(block, dict) else {}
    current = str(b.get("advertiser_id") or "")
    if current and b.get("enabled") is True:
        # Round 537: the Overview reads the rows the nightly read publishes.
        out.append(f"<p><b>Connected:</b> {e(str(b.get('name') or current))}. "
                   f"<a href='/c/{e(slug, quote=True)}/ads/tiktok'>Open the TikTok Ads overview</a></p>")
    if not agency_ok and str((agency_block or {}).get("status") or "") == "failed":
        # Round 536: the nightly read found the agency's sign in refused.
        out.append("<p class='muted'>TikTok refused your agency's sign in on the last read. An owner or admin "
                   "signs in again on the agency's TikTok Ads page.</p></div>")
        return "".join(out)
    if not agency_ok:
        out.append("<p class='muted'>Your agency has not signed in to TikTok yet. An owner or admin signs in on "
                   "the agency's TikTok Ads page first.</p></div>")
        return "".join(out)
    ads = [a for a in (agency_block or {}).get("advertisers") or [] if isinstance(a, dict)]
    if not ads:
        out.append("<p class='muted'>The agency's sign in lists no advertisers. Sign in again on the agency's "
                   "TikTok Ads page after adding them to the Business Center.</p></div>")
        return "".join(out)
    opts = "".join(f"<option value='{e(a.get('advertiser_id', ''), quote=True)}'"
                   f"{' selected' if a.get('advertiser_id') == current else ''}>"
                   f"{e(a.get('name') or a.get('advertiser_id') or '')}</option>" for a in ads)
    out.append(f"<form method='post' action='/c/{e(slug, quote=True)}/tiktok'>"
               f"<input type='hidden' name='t' value='{e(token, quote=True)}'>"
               "<input type='hidden' name='op' value='pick'>"
               "<label for='tt-adv'>The advertiser that holds this client's TikTok ads</label> "
               f"<select id='tt-adv' name='advertiser_id' required>{opts}</select> "
               "<button class='btn' type='submit'>Use this advertiser</button></form>"
               "<p class='muted'>One advertiser belongs to one client. Connected advertisers count toward the "
               "plan like Meta ad accounts.</p></div>")
    return "".join(out)
