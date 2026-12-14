"""Round 171: Connect with Shopify (Jefe, Oct 8 2026: "it just sucks that I
can't just do an email login").

Shopify stopped issuing the pasted Admin API tokens (shpat_) for new stores on
Jan 1 2026: a store admin can no longer make the custom app that printed one.
So the client signs in to Shopify instead, the way every other connection
here works: our own Shopify app, the authorization code grant, read access to
orders only. Jefe's decision, Oct 8: both, link first. The app starts with
custom distribution (an install link per client store, made in Shopify's Dev
Dashboard) and the same app goes to public review so one button replaces the
links later. Nothing here changes for either; only the app's settings do.

Two ways in, one callback:
  * From our side: Connections, the store's domain, Connect with Shopify.
    POST /c/<slug>/connect/shopify/start sends the person to the store's own
    approval screen.
  * From Shopify's side: the client opens the install link, approves, and
    Shopify sends them to the app's address, GET /shopify/app?shop=...&hmac=...
    That store must already be named on exactly one client here (the
    connected store, or one an agency person typed in Connections); it then
    goes to the same approval screen. A store named nowhere connects nothing.
  * GET /connect/shopify/callback checks Shopify's signature, our signed
    state, the browser it started in and the store, trades the code for the
    store's token and keeps it where the pipeline already reads it
    (Secret Manager, shopify-token-<slug>). The token is never shown.
  * POST /shopify/webhooks: app/uninstalled marks the connection signed out
    (nothing is deleted); the three privacy topics Shopify requires
    (customers/data_request, customers/redact, shop/redact) are answered and
    recorded for staff. We read orders without customer names, emails or
    addresses, so a customer request touches nothing we hold; a shop
    removal is listed on /admin/readiness for Jefe to decide, never acted on.

The app's client id and secret live in Secret Manager
(shopify-app-client-id, shopify-app-client-secret). Until both are there, the
button says the connection is not set up yet and the token form still works
for a store that already has a token.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import secrets
import threading
import time
import urllib.parse

SHOP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}\.myshopify\.com$")
SCOPE = "read_orders"
CALLBACK_PATH = "/connect/shopify/callback"
APP_PATH = "/shopify/app"
WEBHOOK_PATH = "/shopify/webhooks"
SECRET_CLIENT_ID = "shopify-app-client-id"
SECRET_CLIENT_SECRET = "shopify-app-client-secret"
COOKIE = "sept_shopify_oauth"
STATE_TTL = 900            # seconds a sign in may take
SIGNED_AGE = 600           # how old Shopify's own signed query may be (seconds)
COMPLIANCE = "shopify_compliance"
PRIVACY_TOPICS = ("customers/data_request", "customers/redact", "shop/redact")
SETUP_TTL = 300.0          # how long "is the app set up" is remembered per instance


def clean_shop(value) -> str:
    """The store's myshopify.com domain, or "" when it is not one. A store
    address is always its myshopify.com name here (Shopify's OAuth host)."""
    s = str(value or "").strip().lower()
    s = re.sub(r"^https?://", "", s).split("/", 1)[0].strip()
    return s if SHOP_RE.fullmatch(s) else ""


def query_hmac_ok(pairs, secret: str, now: float | None = None) -> bool:
    """Shopify's signature on a query string (the app address and the
    callback): HMAC-SHA256, hex, over every parameter but hmac (and the old
    signature), sorted, joined key=value with &. A query older than a day
    is refused."""
    if not secret:
        return False
    items = [(str(k), str(v)) for k, v in pairs]
    given = next((v for k, v in items if k == "hmac"), "")
    if not given:
        return False
    rest = sorted((k, v) for k, v in items if k not in ("hmac", "signature"))
    msg = "&".join(f"{k}={v}" for k, v in rest)
    want = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    if not _same(want, given.lower()):
        return False
    ts = next((v for k, v in items if k == "timestamp"), "")
    try:
        age = (now if now is not None else time.time()) - int(ts)
    except ValueError:
        return False
    return -300 <= age <= SIGNED_AGE


def _same(a, b) -> bool:
    """A constant time compare that refuses, never raises, on odd input
    (compare_digest raises on non ASCII text)."""
    try:
        return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def body_hmac_ok(raw: bytes, header: str, secret: str) -> bool:
    """A webhook's signature: base64 HMAC-SHA256 of the raw body."""
    if not secret or not header:
        return False
    want = base64.b64encode(hmac.new(secret.encode(), raw or b"", hashlib.sha256).digest()).decode()
    return _same(want, str(header).strip())


def _mac(key: str, *parts) -> str:
    return hmac.new(key.encode(), ("shopify-oauth|" + "|".join(str(p) for p in parts)).encode(),
                    hashlib.sha256).hexdigest()[:40]


def make_state(key: str, slug: str, shop: str, nonce: str, by: str, now: float | None = None) -> str:
    """slug.ts.by.mac: who is connecting which store for which client,
    signed with the portal's secret and bound to the browser's nonce. Only
    letters, digits, dot, dash and underscore (review R171-1): Shopify's
    libraries encode other characters differently when they sign the
    callback, so nothing else ever rides in the state."""
    ts = str(int(now if now is not None else time.time()))
    by_part = base64.urlsafe_b64encode(str(by or "").encode()[:120]).decode().rstrip("=") or "_"
    return ".".join((slug, ts, by_part, _mac(key, slug, shop, nonce, ts, by_part)))


def check_state(key: str, state: str, shop: str, nonce: str, now: float | None = None) -> tuple[str, str]:
    """(slug, by) when the state is ours, for this store, from this browser
    and not too old; ("", "") otherwise."""
    if not key or not nonce:
        return "", ""
    parts = str(state or "").rsplit(".", 3)
    if len(parts) != 4:
        return "", ""
    slug, ts, by_part, mac = parts
    if not slug or not _same(mac, _mac(key, slug, shop, nonce, ts, by_part)):
        return "", ""
    try:
        age = (now if now is not None else time.time()) - int(ts)
    except ValueError:
        return "", ""
    if not 0 <= age <= STATE_TTL:
        return "", ""
    try:
        by = base64.urlsafe_b64decode(by_part + "=" * (-len(by_part) % 4)).decode() if by_part != "_" else ""
    except Exception:  # noqa: BLE001
        return "", ""
    return slug, by


def authorize_url(shop: str, client_id: str, redirect: str, state: str) -> str:
    """The store's own approval screen (offline access: the token is the
    store's, not one person's)."""
    q = urllib.parse.urlencode({"client_id": client_id, "scope": SCOPE, "redirect_uri": redirect, "state": state})
    return f"https://{shop}/admin/oauth/authorize?{q}"


def granted_ok(scope_text) -> bool:
    """Did the store grant what the read needs? read_all_orders implies it."""
    got = {s.strip() for s in str(scope_text or "").split(",") if s.strip()}
    return bool(got & {"read_orders", "read_all_orders", "write_orders"})


def stores_named(docs, shop: str, *, agency_only: bool = False) -> list:
    """The clients that name this store: connected to it, or waiting for it.
    agency_only (the install link, review R171-2): a store only waiting
    counts when an agency person named it, never a client's own sign in."""
    out = []
    for d in docs or []:
        sh = d.get("shopify") if isinstance(d.get("shopify"), dict) else {}
        pending = clean_shop(sh.get("pending_shop"))
        if shop and (clean_shop(sh.get("shop")) == shop
                     or (pending == shop and (sh.get("pending_agency") is True or not agency_only))):
            out.append(d)
    return out


def _page_card(title: str, words: str, tone: str = "") -> str:
    return (f"<div class='card{(' ' + tone) if tone else ''}' style='max-width:640px;margin:40px auto'>"
            f"<h2>{html.escape(title)}</h2><p class='muted'>{words}</p></div>")


# ------------------------------------------------------------------ the routes

def register(host):
    """Routes on the portal (host is portal/app.py)."""
    from flask import abort, make_response, redirect, request

    app = host.app
    cache = {"at": 0.0, "pair": None, "miss": 0.0}
    lock = threading.Lock()

    def app_keys():
        """(client id, client secret) or None while the app is not set up.
        Remembered a few minutes per instance; a failure is not remembered."""
        with lock:
            if cache["pair"] and time.monotonic() - cache["at"] < SETUP_TTL:
                return cache["pair"]
            if cache["miss"] and time.monotonic() - cache["miss"] < 60:
                return None
        try:
            pair = (host._get_secret(SECRET_CLIENT_ID), host._get_secret(SECRET_CLIENT_SECRET))  # noqa: SLF001
        except Exception:  # noqa: BLE001 - not set up yet
            pair = ("", "")
        if not (pair[0] and pair[1]):
            with lock:
                cache["miss"] = time.monotonic()
            return None
        with lock:
            cache.update(at=time.monotonic(), pair=pair)
        return pair

    def redirect_uri() -> str:
        return f"{host.BASE_URL}{CALLBACK_PATH}"

    def to_shopify(slug: str, shop: str, by: str):
        keys = app_keys()
        if keys is None:
            return None
        nonce = secrets.token_urlsafe(24)
        state = make_state(host.PORTAL_SECRET, slug, shop, nonce, by)
        from src import store
        store.upsert(slug, {"shopify": {"pending_shop": shop,
                                       "pending_oauth": hashlib.sha256(state.encode()).hexdigest()}})
        resp = make_response(redirect(authorize_url(shop, keys[0], redirect_uri(), state), code=303))
        resp.set_cookie(COOKIE, nonce, max_age=STATE_TTL, httponly=True, secure=True, samesite="Lax",
                        path=CALLBACK_PATH)
        return resp

    def back(slug: str, word: str):
        return redirect(f"/c/{urllib.parse.quote(slug, safe='')}?k={host._link_key(slug)}"  # noqa: SLF001
                        f"&tab=connections&shopify={word}", code=303)

    @app.post("/c/<slug>/connect/shopify/start")
    def shopify_start(slug):
        """From Connections: the store's domain, then Shopify's approval."""
        slug = str(slug or "")[:128]
        host.require_key(slug)
        actor = host._require_cap(slug, "connect")  # noqa: SLF001
        if not _same(str(request.form.get("t") or ""), host.mark_sign(slug, actor)):
            abort(403)
        shop = clean_shop(request.form.get("shop"))
        if not shop:
            return back(slug, "err-domain")
        if app_keys() is None:
            return back(slug, "err-setup")
        from src import store
        try:
            elsewhere = [d for d in stores_named(store.list_all(), shop) if str(d.get("slug")) != slug]
        except Exception:  # noqa: BLE001 - an unread list is never a free store
            return back(slug, "err-store")
        if elsewhere:
            # Review R171-2: one store, one client. Never a second claim.
            return back(slug, "err-taken")
        # The store this client is waiting for, so the install link from
        # Shopify's side finds this client too, when an agency person (setup
        # on this client) named it.
        store.upsert(slug, {"shopify": {"pending_shop": shop, "pending_by": actor,
                                        "pending_agency": bool(host._can(slug, "setup")),  # noqa: SLF001
                                        "pending_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}})
        return to_shopify(slug, shop, actor)

    @app.get(APP_PATH)
    def shopify_app():
        """Shopify's side: the install link ends here, signed by Shopify."""
        keys = app_keys()
        if keys is None:
            return host._page("Shopify", _page_card("Shopify is not set up here yet",
                                                   "This connection is not switched on yet. Nothing was connected."),
                              title="Shopify"), 503  # noqa: SLF001
        if not query_hmac_ok(request.args.items(multi=True), keys[1]):
            abort(403)
        shop = clean_shop(request.args.get("shop"))
        if not shop:
            abort(400)
        from src import store
        try:
            named = stores_named(store.list_all(), shop, agency_only=True)
        except Exception:  # noqa: BLE001
            return host._page("Shopify", _page_card("Try again in a minute",
                                                   "The client list could not be read just now. Nothing was connected."),
                              title="Shopify"), 503  # noqa: SLF001
        if len(named) != 1:
            words = (f"{html.escape(shop)} is not linked to a client here yet. Ask your agency to add this store on "
                     "your Connections tab, then open the install link again. Nothing was connected."
                     if not named else
                     f"{html.escape(shop)} is named on more than one client here, so it was not connected. "
                     "Ask your agency to keep it on one client. Nothing was connected.")
            return host._page("Shopify", _page_card("One more step", words), title="Shopify")  # noqa: SLF001
        return to_shopify(str(named[0]["slug"]), shop, "Shopify install link")

    @app.get(CALLBACK_PATH)
    def shopify_callback():
        keys = app_keys()
        if keys is None:
            abort(503)
        if not query_hmac_ok(request.args.items(multi=True), keys[1]):
            abort(403)
        shop = clean_shop(request.args.get("shop"))
        slug, by = check_state(host.PORTAL_SECRET, str(request.args.get("state") or ""), shop,
                               str(request.cookies.get(COOKIE) or ""))
        if not shop or not slug:
            abort(403)
        from src import store
        doc = store.get(slug) or {}
        sh = doc.get("shopify") if isinstance(doc.get("shopify"), dict) else {}
        attempt = hashlib.sha256(str(request.args.get("state") or "").encode()).hexdigest()
        if shop != clean_shop(sh.get("pending_shop")) or not _same(sh.get("pending_oauth", ""), attempt):
            abort(403)   # a newer connection or sign in superseded this attempt
        try:
            elsewhere = [d for d in stores_named(store.list_all(), shop) if str(d.get("slug")) != slug]
        except Exception:  # noqa: BLE001 - retry without exchanging or storing a token
            abort(503)
        if elsewhere:
            abort(403)
        code = str(request.args.get("code") or "")
        if not code:
            return host._page("Shopify", _page_card("Connection cancelled", "No access was granted."),
                              title="Shopify")  # noqa: SLF001
        try:
            r = host.requests.post(f"https://{shop}/admin/oauth/access_token",
                                   json={"client_id": keys[0], "client_secret": keys[1], "code": code}, timeout=30,
                                   allow_redirects=False)
            tok = r.json() if r.status_code == 200 else {}
        except Exception:  # noqa: BLE001
            tok = {}
        token = str((tok or {}).get("access_token") or "")
        if not token:
            return host._page("Shopify", _page_card("Shopify did not connect",
                                                   "Shopify did not return access for this store. Nothing was connected; "
                                                   "try again from Connections.", "warn"), title="Shopify")  # noqa: SLF001
        if not granted_ok(tok.get("scope")):
            return host._page("Shopify", _page_card("Shopify did not connect",
                                                   "The store did not grant access to its orders, which the reports read. "
                                                   "Nothing was connected.", "warn"), title="Shopify")  # noqa: SLF001
        host._store_secret(f"shopify-token-{slug}", token)  # noqa: SLF001
        expiring = bool(tok.get("refresh_token") or tok.get("expires_in"))
        if tok.get("refresh_token"):
            host._store_secret(f"shopify-refresh-{slug}", str(tok["refresh_token"]))  # noqa: SLF001
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        store.upsert(slug, {"shopify": {"shop": shop, "connected_at": now, "connected_by": by or "Shopify sign in",
                                        "method": "shopify_sign_in", "scope": str(tok.get("scope") or "")[:200],
                                        "token_expires": expiring, "pending_shop": "", "pending_oauth": "", "uninstalled_at": ""}})
        try:
            store.mark_auth(slug, "shopify", "")
        except Exception:  # noqa: BLE001
            pass
        kick = host._kick_pipeline(slug, "shopify")  # noqa: SLF001
        name = html.escape(str(doc.get("name") or slug))
        resp = make_response(host._page("Shopify", _page_card(  # noqa: SLF001
            "Shopify is connected",
            f"{html.escape(shop)} is connected to {name}. Orders are read with the other platforms"
            + (" starting now." if kick == host.KICK_STARTED else " at the next scheduled read.")
            + " You can close this tab.", "ok"), title="Shopify"))
        resp.delete_cookie(COOKIE, path=CALLBACK_PATH)
        return resp

    @app.post(WEBHOOK_PATH)
    def shopify_webhooks():
        """Shopify's webhooks, signed with the app's secret. Always quick."""
        keys = app_keys()
        if keys is None or (request.content_length or 0) > 200000:
            return "", 401
        raw = request.get_data(cache=False, as_text=False) or b""
        if len(raw) > 200000 or not body_hmac_ok(raw, request.headers.get("X-Shopify-Hmac-Sha256", ""),
                                                                  keys[1]):
            return "", 401
        topic = str(request.headers.get("X-Shopify-Topic") or "")[:60]
        shop = clean_shop(request.headers.get("X-Shopify-Shop-Domain"))
        from src import store
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if topic == "app/uninstalled" and shop:
            try:
                for d in [x for x in store.list_all()
                          if clean_shop(((x.get("shopify") or {}) if isinstance(x.get("shopify"), dict) else {})
                                        .get("shop")) == shop]:
                    store.upsert(str(d["slug"]), {"shopify": {"uninstalled_at": now}})
                    store.mark_auth(str(d["slug"]), "shopify", "The store removed our Shopify app. Connect it again.")
            except Exception:  # noqa: BLE001 - Shopify retries a failed delivery
                return "", 500
            return "", 200
        if topic in PRIVACY_TOPICS:
            try:
                # Create once: a retry must not reset staff's handled state
                # or the first receipt time. Hashing avoids ID sanitization collisions.
                wid = str(request.headers.get("X-Shopify-Webhook-Id") or hashlib.sha256(raw).hexdigest())
                event_id = hashlib.sha256((shop + "|" + topic + "|" + wid).encode()).hexdigest()
                collection = store.db().collection(COMPLIANCE)
                # Honor records written before event IDs were hashed, too.
                legacy = collection.document(re.sub(r"[^A-Za-z0-9_-]", "_", wid[:80])).get()
                previous = legacy.to_dict() if legacy.exists else {}
                if previous and previous.get("topic") == topic and previous.get("shop") == shop:
                    return "", 200
                ref = collection.document(event_id)
                try:
                    ref.create({"topic": topic, "shop": shop, "received_at": now, "handled": False,
                                "holds": "orders without customer names, emails or addresses"})
                except Exception as exc:  # noqa: BLE001
                    if type(exc).__name__ not in ("AlreadyExists", "Exists"):
                        raise
            except Exception:  # noqa: BLE001
                return "", 500
            return "", 200
        return "", 200

    return {"app_keys": app_keys, "clean_shop": clean_shop,
            "forget": lambda: cache.update(at=0.0, pair=None, miss=0.0)}
