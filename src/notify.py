"""Alert delivery. Pluggable channels, never required, never load bearing.

Three principles, in order of importance:

1. **In platform is the floor and it is always on.** Every event is written to
   `run_log` and surfaces in `v_health` and the portal's freshness pills before
   any external channel is considered. A system whose only record of a failure
   is a webhook that might be down is not recording failures.

2. **Nothing here can take down a run.** Every send is wrapped, every failure is
   swallowed. A run that succeeded must never look failed because a webhook
   400'd, and a client must never lose a report because their Slack workspace
   was deleted.

3. **The channel is a choice, per recipient.** Each agency picks its own for
   events about its clients (round 120), a client can override it, and
   September's own defaults cover everything else. Nobody should have to adopt
   a chat tool to use this.

Round 120 (Jefe, Sep 25 2026): "if this is for alerts it should go to slack,
email, asana, or google chat". Telegram is gone. An agency's webhook and Asana
token live in Secret Manager under the name its settings record, never in a
document; its email addresses and Asana project are not secret and sit on the
agency's settings.

Round 121 (Jefe, Sep 25 2026): "for the email alerts it should just be a
connection that they can sign in to". Email is sent from a mailbox the agency
signs in to with Google, through the Gmail API, with a permission that only
sends (gmail.send reads nothing in the mailbox). There is no mail server to
configure anywhere. The sign in is kept alive and checked by the Brain's
scheduled pass, because a Gmail sign in also ends on a password change and
after six months unused, and a dead alert channel cannot report itself.

Round 122 (Jefe, Sep 25 2026): alerts are "for one account, selected accounts
or all accounts", alerts about the same account land "on the same email
thread", and Slack (and Asana, "in however way that works") can be "one chat
for whatever amount of accounts" or "individual chats per account". So an
agency has any number of destinations (`alerts.routes`), each a Slack or
Google Chat space, a set of email recipients or an Asana project, each for all
its accounts, one account or the ones it picked. An alert about a client goes
to every destination that covers that client. Alerts about the same client
stay together: one Gmail thread per destination and client, one Google Chat
thread (threadKey), and in Asana one task per client with each new alert a
comment on it (or a new task per alert, the agency's choice). Slack's incoming
webhooks cannot reply in a thread, so a Slack destination gets each alert as
a message that starts with the client's name.

Adding a channel is adding one function and one line to CHANNELS. Nothing else
in the codebase knows which channels exist.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import re
import secrets as _secrets
import html as _html
from email.message import EmailMessage
from email.utils import formataddr as _formataddr

import requests

from . import config

TIMEOUT = 15

# What an agency can pick on its alerts page, in the order it is shown.
AGENCY_CHANNELS = ("slack", "google_chat", "email", "asana")
LABELS = {"none": "Only inside the platform", "slack": "Slack", "google_chat": "Google Chat",
          "email": "Email", "asana": "Asana"}
# The only hosts a webhook an agency types may point at, so a settings page
# can never be used to make the platform call anywhere else.
WEBHOOK_PREFIX = {"slack": "https://hooks.slack.com/", "google_chat": "https://chat.googleapis.com/"}
EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")
MAX_EMAILS = 10

# Destinations (round 122).
MAX_ROUTES = 50
SCOPES = ("all", "one", "some")
ASANA_MODES = ("task_per_account", "task_per_alert")
# Gmail keeps at most 100 messages in a conversation; a thread starts again
# before that.
THREAD_CAP = 90
# The test button's own account, so two tests land in one thread and show the
# threading works without touching a client's thread.
TEST_ACCOUNT = "__test__"
ASANA_API = "https://app.asana.com/api/1.0"

# Email through a mailbox someone signed in to (round 121).
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.send"
# What the page, the test and the record say when the mailbox's sign in is
# gone. One sentence, so every place that meets it says the same thing.
MAILBOX_LOST = "The mailbox's sign in stopped working. Sign in again on the Alerts page."
NO_MAILBOX = "No mailbox is signed in to send email from. Sign in on the Alerts page."
# Said at the foot of an alert that went to September's own channel because
# the agency's mailbox could not send it.
REROUTED = "(Sent here because the agency's alert mailbox needs to sign in again.)"

# Round 132 (portal/sender.py): which mailbox an email is sent from when the
# agency has not signed in its own (a white label agency's no reply mailbox,
# else the platform's; a client with no agency, the platform's), and the
# white label header of its HTML part. The portal sets SENDER and
# SENDER_LOST when it starts. The pipeline image carries no portal, so there
# an email goes from the agency's own mailbox or not at all, as before.
SENDER = None
SENDER_LOST = None


# A display name is text: no control characters, quotes or angle brackets.
_SAFE_NAME = re.compile(r"[\x00-\x1f\x7f\"<>\\]")


class NotConfigured(RuntimeError):
    """A channel that cannot send until someone sets it up. Said, not hidden."""


class MailboxSignInLost(NotConfigured):
    """The connected mailbox's sign in was revoked or expired, or no longer
    allows sending: a password change, six months unused, access removed in
    the Google Account, a Workspace admin's policy. Only a new sign in fixes
    it, so it says exactly that; `detail` keeps Google's own words."""

    def __init__(self, detail: str = ""):
        super().__init__(MAILBOX_LOST)
        self.detail = str(detail or "")[:300]


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


# --- threads (round 122) -----------------------------------------------------
# Where one destination's conversation about one client lives: the Gmail
# thread and the first and last Message-ID, or the Asana task. Keyed by the
# agency, the destination and the client, so two destinations never share a
# thread and a client never lands in another's.

def thread_key(oid: str, rid: str, slug: str) -> str:
    return hashlib.sha256(f"{oid}|{rid}|{slug}".encode()).hexdigest()[:32]


def thread_title(name: str, slug: str) -> str:
    """The subject of an account's email thread and the name of its Asana
    task. The same every time, because a thread is only a thread while its
    subject stays the same."""
    if slug == TEST_ACCOUNT:
        return "Alerts test"
    return f"{str(name or slug).strip()[:100]}: alerts"


def _thread_ref(key: str):
    from . import store
    return store.db().collection("alert_threads").document(key)


def _thread_get(key: str) -> dict:
    snap = _thread_ref(key).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def _thread_put(key: str, data: dict) -> None:
    _thread_ref(key).set(data)


# --- channels ---------------------------------------------------------------
# Each takes (target, text) and returns None. Raising is fine: send() catches.

def _post(url: str, payload: dict) -> None:
    r = requests.post(url, json=payload, timeout=TIMEOUT)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")


def _slack(target: str, text: str) -> None:
    _post(target, {"text": text})


def _google_chat(target: str, text: str) -> None:
    """A space webhook, or (round 122) {"url", "thread_key"}: Google Chat
    finds the thread with that key and replies in it, or starts it."""
    raw = str(target or "").strip()
    url, key = raw, ""
    if raw.startswith("{"):
        try:
            got = json.loads(raw)
        except ValueError:
            got = {}
        url, key = str((got or {}).get("url") or ""), str((got or {}).get("thread_key") or "")
    if not key:
        _post(url, {"text": text})
        return
    sep = "&" if "?" in url else "?"
    _post(f"{url}{sep}messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD",
          {"text": text, "thread": {"threadKey": key}})


def _discord(target: str, text: str) -> None:
    _post(target, {"content": text})


def mailbox_secret_name(oid: str) -> str:
    """Where an agency's mailbox sign in (a Google refresh token) is kept."""
    return "alerts-mail-" + re.sub(r"[^A-Za-z0-9_-]", "-", str(oid or ""))[:200]


def mailbox_secret_value(refresh: str, account: str) -> str:
    """What is stored in Secret Manager for a mailbox: the sign in and the
    mailbox it belongs to, together, so a send can never pair one mailbox's
    sign in with another's address."""
    return json.dumps({"refresh_token": str(refresh or ""), "account": str(account or "")})


def _mailbox_secret(raw) -> tuple[str, str]:
    """(refresh token, mailbox) from a stored value; ("", "") for anything
    else, such as the marker a disconnect leaves."""
    text = str(raw or "").strip()
    if not text.startswith("{"):
        return ("", "")
    try:
        got = json.loads(text)
    except ValueError:
        return ("", "")
    if not isinstance(got, dict):
        return ("", "")
    return (str(got.get("refresh_token") or ""), str(got.get("account") or "").strip().lower())


def mail_target(refresh: str, sender: str, to, since: str = "", thread: dict | None = None,
                brand: dict | None = None, box: str = "") -> str:
    """The email channel's target: who sends, with what sign in, to whom.
    JSON, so no address or token can be split in the wrong place. `since` is
    when that sign in was made, so a failure is only ever recorded against
    the sign in that failed, never a newer one. `thread` (round 122): the
    account's thread, {"key", "subject"}. Round 132: `brand` ({name, logo}),
    a white label agency's header for an HTML part; `box`, which platform
    mailbox sends ("platform" or "white_label"; "" for the agency's own)."""
    body = {"provider": "google", "refresh": str(refresh or ""), "from": str(sender or ""),
            "to": [str(a) for a in (to or [])], "since": str(since or "")}
    if thread:
        body["thread"] = dict(thread)
    if isinstance(brand, dict) and str(brand.get("name") or "").strip():
        body["brand"] = {"name": str(brand.get("name") or "")[:80], "logo": str(brand.get("logo") or "")[:500]}
    if box:
        body["box"] = str(box)
    return json.dumps(body)


def _mail_parts(target: str) -> dict:
    raw = str(target or "").strip()
    if raw.startswith("{"):
        try:
            got = json.loads(raw)
        except ValueError:
            got = {}
        return got if isinstance(got, dict) else {}
    # A bare list of addresses (a client row's target, set by September's
    # staff): who to send to, and no mailbox to send from yet.
    return {"to": [a.strip() for a in raw.split(",")]}


def _oauth_client() -> dict:
    from . import auth
    return json.loads(auth.get_secret(config.SECRET_GOOGLE_OAUTH_CLIENT))


def google_access(refresh: str) -> str:
    """A short lived access token for the mailbox. MailboxSignInLost when
    Google says the sign in is gone or no longer allows sending; anything
    else (a network error, Google down) is a RuntimeError, which is not the
    mailbox's fault and changes nothing on record."""
    if not str(refresh or "").strip():
        raise MailboxSignInLost("no sign in is stored")
    oauth = _oauth_client()
    r = requests.post(GOOGLE_TOKEN_URL, timeout=TIMEOUT, data={
        "client_id": oauth["client_id"], "client_secret": oauth["client_secret"],
        "refresh_token": str(refresh).strip(), "grant_type": "refresh_token"})
    try:
        body = r.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    if body.get("access_token"):
        granted = str(body.get("scope") or "").split()
        if granted and GMAIL_SCOPE not in granted:
            raise MailboxSignInLost("the sign in does not allow sending email")
        return str(body["access_token"])
    if body.get("error") == "invalid_grant":
        raise MailboxSignInLost(str(body.get("error_description") or "invalid_grant"))
    raise RuntimeError(f"Google token refresh failed: HTTP {r.status_code} {str(body.get('error') or '')[:80]}".strip())


def _gmail_reason(r) -> str:
    try:
        err = (r.json() or {}).get("error") or {}
    except ValueError:
        return r.text[:300]
    if not isinstance(err, dict):
        return str(err)[:300]
    bits = [str(err.get("message") or ""), str(err.get("status") or "")]
    for d in err.get("details") or err.get("errors") or []:
        if isinstance(d, dict):
            bits.append(str(d.get("reason") or ""))
    return " ".join(b for b in bits if b)[:300]


def _thread_state(thread: dict | None, sender: str, subject: str) -> dict:
    """The account's thread to reply in, or {} to start one: none yet, the
    mailbox or the subject changed since (a thread is one mailbox and one
    subject), or it is near Gmail's limit of a hundred messages."""
    if not thread or not thread.get("key"):
        return {}
    try:
        got = _thread_get(str(thread["key"])) or {}
    except Exception:  # noqa: BLE001 - no thread is a new thread
        return {}
    if (got.get("from") != sender or got.get("subject") != subject or not got.get("thread_id")
            or not got.get("message_id") or int(got.get("count") or 0) >= THREAD_CAP):
        return {}
    return got


_URL = re.compile(r"https://[^\s<>\"']+")


def html_email(text: str, brand: dict) -> str:
    """Round 132: the HTML part of a white label agency's email: its email
    logo at the top (else its name in text), then the same words as the text
    part, every character escaped and each https link made a link. Built
    here, the one place an email is built."""
    name = str((brand or {}).get("name") or "").strip()
    logo = str((brand or {}).get("logo") or "").strip()
    if logo.startswith("https://") and not any(c in logo for c in "\"'<> "):
        head = (f'<img src="{_html.escape(logo, quote=True)}" alt="{_html.escape(name, quote=True)}" '
                'style="display:inline-block;max-width:100%;max-height:60px;width:auto;height:auto;border:0">')
    else:
        head = f'<span style="font-size:20px;font-weight:700;color:#17283B">{_html.escape(name)}</span>'
    parts, at = [], 0
    for m in _URL.finditer(text):
        url = m.group(0).rstrip(".,;:)")
        end = m.start() + len(url)
        parts.append(_html.escape(text[at:m.start()]))
        parts.append(f'<a href="{_html.escape(url, quote=True)}" style="color:#1F5FBF">{_html.escape(url)}</a>')
        at = end
    parts.append(_html.escape(text[at:]))
    body = "".join(parts)
    return ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"></head>'
            '<body style="margin:0;padding:0;background:#F5F7FA">'
            '<div style="max-width:640px;margin:0 auto;padding:24px 16px">'
            '<div style="background:#FFFFFF;border:1px solid #E3E8EF;border-radius:8px;padding:22px 24px;'
            'font-family:Arial,Helvetica,sans-serif;color:#17283B">'
            f'<div style="text-align:center;padding:0 0 16px;border-bottom:1px solid #E3E8EF">{head}</div>'
            f'<div style="white-space:pre-wrap;font-size:14px;line-height:1.55;padding-top:16px">{body}</div>'
            "</div></div></body></html>")


def _mime(sender: str, to: list, subject: str, text: str, state: dict,
          brand: dict | None = None) -> tuple[bytes, str]:
    """The message, with a Message-ID of our own so the next one in the
    thread can refer to it, and In-Reply-To and References when it continues
    a thread (Gmail threads a recipient's copy only on those). Round 132: a
    white label agency's email (`brand`) gets an HTML alternative with its
    logo and its name as the sender's display name; the text part is the
    same either way."""
    mid = f"<alert.{_secrets.token_hex(12)}@{sender.rsplit('@', 1)[-1]}>"
    msg = EmailMessage()
    name = _SAFE_NAME.sub(" ", str((brand or {}).get("name") or "")).strip()
    msg["From"] = _formataddr((name, sender)) if brand and name else sender
    msg["To"], msg["Subject"] = ", ".join(to), subject
    msg["Message-ID"] = mid
    if state:
        first, last = str(state["message_id"]), str(state.get("last_id") or state["message_id"])
        msg["In-Reply-To"] = last
        msg["References"] = first if first == last else f"{first} {last}"
    msg.set_content(text)
    if brand and name:
        msg.add_alternative(html_email(text, brand), subtype="html")
    return msg.as_bytes(), mid


def _gmail_send(access: str, raw: bytes, thread_id: str = ""):
    body = {"raw": base64.urlsafe_b64encode(raw).decode()}
    if thread_id:
        body["threadId"] = thread_id
    return requests.post(GMAIL_SEND_URL, timeout=TIMEOUT, json=body,
                         headers={"Authorization": f"Bearer {access}"})


def _email(target: str, text: str) -> None:
    """Send through the Gmail API as the signed in mailbox. target:
    mail_target(), or a bare address list, which has no mailbox and says so.
    With a thread (round 122) the subject is the account's and the message
    continues the account's thread; without one the first line is the
    subject."""
    t = _mail_parts(target)
    to = [str(a).strip() for a in (t.get("to") or []) if EMAIL.match(str(a).strip())][:MAX_EMAILS]
    if not to:
        raise NotConfigured("No email address to send to.")
    sender = str(t.get("from") or "").strip()
    if t.get("provider") != "google" or not str(t.get("refresh") or "").strip() or not EMAIL.match(sender):
        raise NotConfigured(NO_MAILBOX)
    access = google_access(t["refresh"])
    thread = t.get("thread") if isinstance(t.get("thread"), dict) and t["thread"].get("key") else None
    first = next((ln for ln in text.splitlines() if ln.strip()), "Alert")
    subject = (str(thread.get("subject") or "") if thread else "").strip()[:120] or first.strip()[:120]
    state = _thread_state(thread, sender, subject)
    brand = t.get("brand") if isinstance(t.get("brand"), dict) else None
    raw, mid = _mime(sender, to, subject, text, state, brand)
    r = _gmail_send(access, raw, str(state.get("thread_id") or ""))
    if r.status_code in (400, 404) and state:
        # The thread is gone from the mailbox (deleted): start a new one.
        state = {}
        raw, mid = _mime(sender, to, subject, text, state, brand)
        r = _gmail_send(access, raw)
    if r.status_code < 400:
        if thread:
            try:
                sent = r.json() or {}
            except ValueError:
                sent = {}
            try:
                _thread_put(str(thread["key"]), {
                    "thread_id": str(sent.get("threadId") or state.get("thread_id") or ""),
                    "message_id": str(state.get("message_id") or mid), "last_id": mid,
                    "subject": subject, "from": sender,
                    "count": int(state.get("count") or 0) + 1, "updated_at": _now()})
            except Exception:  # noqa: BLE001 - sent; the next one starts a thread
                pass
        return
    why = _gmail_reason(r)
    if r.status_code == 401:
        raise MailboxSignInLost(f"Gmail answered HTTP 401: {why}")
    if r.status_code == 403 and ("insufficient" in why.lower() or "SCOPE_INSUFFICIENT" in why):
        raise MailboxSignInLost("the sign in does not allow sending email")
    if r.status_code == 403 and ("SERVICE_DISABLED" in why or "accessNotConfigured" in why
                                 or "has not been used" in why):
        raise NotConfigured("The Gmail API is not switched on in the platform's Google Cloud project.")
    raise RuntimeError(f"Gmail answered HTTP {r.status_code}: {why[:200]}")


def mailbox_check(settings: dict | None, secret) -> tuple[str, str]:
    """Is the agency's mailbox sign in still good? Refreshing it is also what
    keeps it alive: Google ends a sign in unused for six months. ("ok", ""),
    ("needs_sign_in", reason), ("unknown", reason) for a failure that is not
    the mailbox's (nothing on record should change), ("", "") for no mailbox."""
    box = dict((settings or {}).get("mailbox") or {})
    if not box.get("secret"):
        return ("", "")
    try:
        google_access(_mailbox_secret(secret(box["secret"]))[0])
        return ("ok", "")
    except MailboxSignInLost as e:
        return ("needs_sign_in", e.detail or str(e))
    except Exception as e:  # noqa: BLE001 - not the mailbox's fault; say which
        if type(e).__name__ == "NotFound":
            return ("needs_sign_in", "the stored sign in is missing")
        return ("unknown", type(e).__name__)


def _asana_parts(target: str) -> dict:
    raw = str(target or "").strip()
    if raw.startswith("{"):
        try:
            got = json.loads(raw)
        except ValueError:
            got = {}
        got = got if isinstance(got, dict) else {}
        return {"project": str(got.get("project") or "").strip(), "token": str(got.get("token") or "").strip(),
                "mode": got.get("mode") if got.get("mode") in ASANA_MODES else "task_per_alert",
                "thread": got.get("thread") if isinstance(got.get("thread"), dict) else None}
    project, _, token = raw.partition("|")
    return {"project": project.strip(), "token": token.strip(), "mode": "task_per_alert", "thread": None}


def _asana(target: str, text: str) -> None:
    """A project and a token: "<project gid>|<token>" (a new task per alert,
    named by its first line), or (round 122) JSON with a mode. One task per
    account: the account's first alert makes a task named for it, each later
    one is a comment on it, and the task is opened again so it shows."""
    t = _asana_parts(target)
    project, token = t["project"], t["token"]
    if not project.isdigit() or not token:
        raise NotConfigured("Asana needs a project and a token.")
    head = {"Authorization": f"Bearer {token}"}
    first = next((ln for ln in text.splitlines() if ln.strip()), "Alert")
    thread = t["thread"] if t["thread"] and t["thread"].get("key") else None
    if thread and t["mode"] == "task_per_account":
        key = str(thread["key"])
        try:
            state = _thread_get(key) or {}
        except Exception:  # noqa: BLE001 - no record is a new task
            state = {}
        gid = str(state.get("task") or "")
        if gid.isdigit() and state.get("project") == project:
            r = requests.post(f"{ASANA_API}/tasks/{gid}/stories", timeout=TIMEOUT, headers=head,
                              json={"data": {"text": text}})
            if r.status_code < 400:
                try:
                    requests.put(f"{ASANA_API}/tasks/{gid}", timeout=TIMEOUT, headers=head,
                                 json={"data": {"completed": False}})
                except Exception:  # noqa: BLE001 - the comment is the alert
                    pass
                try:
                    _thread_put(key, state | {"count": int(state.get("count") or 0) + 1, "updated_at": _now()})
                except Exception:  # noqa: BLE001
                    pass
                return
            if r.status_code != 404:
                raise RuntimeError(f"Asana answered HTTP {r.status_code}: {r.text[:200]}")
            # The task was deleted: the account gets a new one.
        r = requests.post(f"{ASANA_API}/tasks", timeout=TIMEOUT, headers=head,
                          json={"data": {"name": str(thread.get("name") or first).strip()[:200], "notes": text,
                                         "projects": [project]}})
        if r.status_code >= 400:
            raise RuntimeError(f"Asana answered HTTP {r.status_code}: {r.text[:200]}")
        try:
            gid = str(((r.json() or {}).get("data") or {}).get("gid") or "")
            if gid:
                _thread_put(key, {"task": gid, "project": project, "count": 1, "updated_at": _now()})
        except Exception:  # noqa: BLE001 - made; the next alert makes another
            pass
        return
    r = requests.post(f"{ASANA_API}/tasks", timeout=TIMEOUT, headers=head,
                      json={"data": {"name": first.strip()[:200], "notes": text, "projects": [project]}})
    if r.status_code >= 400:
        raise RuntimeError(f"Asana answered HTTP {r.status_code}: {r.text[:200]}")


def _webhook(target: str, text: str) -> None:
    """Generic. Anything that accepts {"text": ...}: Teams, Zapier, Make, n8n,
    a custom endpoint. Set by September only (deploy.env or a client row),
    never from an agency's settings page."""
    _post(target, {"text": text})


def _none(target: str, text: str) -> None:
    """In platform only. Not a failure mode, a legitimate choice: the event is
    already in run_log, v_health and the portal."""
    return


CHANNELS = {
    "none": _none,
    "in_platform": _none,
    "slack": _slack,
    "google_chat": _google_chat,
    "email": _email,
    "asana": _asana,
    "discord": _discord,
    "webhook": _webhook,
}


def available() -> list[str]:
    """What a client can pick. Used by the portal's settings page."""
    return sorted(CHANNELS)


# --- an agency's destinations (round 122) ------------------------------------

def secret_name(oid: str) -> str:
    """Where round 120's one webhook or Asana token per agency is kept."""
    return "alerts-" + re.sub(r"[^A-Za-z0-9_-]", "-", str(oid or ""))[:200]


def route_secret_name(oid: str, rid: str) -> str:
    """Where one destination's webhook or Asana token is kept."""
    return secret_name(oid)[:190] + "-" + re.sub(r"[^A-Za-z0-9_-]", "-", str(rid or ""))[:40]


def new_route_id() -> str:
    return "r" + _secrets.token_hex(4)


def clean_scope(scope) -> dict:
    """{"mode": "all"} or {"mode": "one" | "some", "clients": [...]}; anything
    else is all accounts, the round 120 meaning of a single channel."""
    s = scope if isinstance(scope, dict) else {}
    mode = s.get("mode") if s.get("mode") in SCOPES else "all"
    seen, clients = set(), []
    for c in s.get("clients") or []:
        c = str(c or "").strip()
        if c and c not in seen:
            seen.add(c)
            clients.append(c)
    if mode == "one":
        clients = clients[:1]
    return {"mode": mode, "clients": clients if mode != "all" else []}


def _clean_route(r) -> dict | None:
    if not isinstance(r, dict) or r.get("type") not in AGENCY_CHANNELS:
        return None
    out = dict(r)
    out["id"] = str(r.get("id") or "")[:40]
    out["scope"] = clean_scope(r.get("scope"))
    return out if out["id"] else None


def routes_of(settings: dict | None) -> list[dict] | None:
    """The agency's destinations. None when it never set any up (September's
    channel applies), [] when it chose none (inside the platform only).
    Round 120's single channel reads as one destination for all accounts, the
    same alerts it sent before."""
    a = dict(settings or {})
    if isinstance(a.get("routes"), list):
        return [r for r in (_clean_route(x) for x in a["routes"]) if r][:MAX_ROUTES]
    ch = str(a.get("channel") or "").strip().lower()
    if not ch:
        return None
    if ch in ("none", "in_platform"):
        return []
    route = {"id": "legacy", "type": ch, "name": "", "scope": {"mode": "all", "clients": []}}
    if ch in WEBHOOK_PREFIX:
        route["secret"] = a.get("secret") or ""
    elif ch == "email":
        route["emails"] = [str(e) for e in (a.get("emails") or [])]
    elif ch == "asana":
        route |= {"asana_project": str(a.get("asana_project") or ""), "secret": a.get("secret") or "",
                  "asana_mode": "task_per_account"}
    else:
        return None
    return [route]


def covers(route: dict, slug: str) -> bool:
    """Does this destination get the alerts about this client?"""
    scope = clean_scope((route or {}).get("scope"))
    return scope["mode"] == "all" or (bool(slug) and slug in scope["clients"])


def _mailbox_target(settings: dict | None, secret, to=None, *, include_lost: bool = False,
                    thread: dict | None = None, brand: dict | None = None) -> str | None:
    """mail_target() for the agency's signed in mailbox; None when it has
    none, or when its sign in is known to be gone (unless include_lost: the
    test button tries anyway, because a person is watching). Sent to `to`,
    else the addresses on its settings, else to the mailbox itself. Round
    132: the mailbox may be a platform one portal/sender.py chose (its
    "kind" goes into the target), and `brand` is a white label header."""
    a = dict(settings or {})
    box = dict(a.get("mailbox") or {})
    if not box.get("secret") or (box.get("status") == "needs_sign_in" and not include_lost):
        return None
    refresh, sender = _mailbox_secret(secret(box["secret"]))
    if not refresh or not EMAIL.match(sender):
        return None
    if to is None:
        to = [str(e) for e in (a.get("emails") or []) if EMAIL.match(str(e))][:MAX_EMAILS]
    return mail_target(refresh, sender, list(to) or [sender], str(box.get("connected_at") or ""), thread,
                       brand=brand, box=str(box.get("kind") or ""))


def _sender_for(settings: dict | None, oid: str = "", org: dict | None = None, *, no_agency: bool = False) -> tuple:
    """(the settings whose mailbox sends, the white label header or None,
    why nothing can send or ""), from SENDER (round 132). Without it, or when
    it fails, the agency's own settings: its own mailbox or nothing, never
    another one. An empty oid is a client with no agency only when the
    caller says so (no_agency); otherwise the agency is unknown, and only
    its own mailbox can send."""
    hook = SENDER
    own = dict(settings or {})
    if hook is None or (not oid and not no_agency):
        return own, None, ""
    try:
        got = hook(str(oid or ""), org, dict(own)) or {}
    except Exception:  # noqa: BLE001 - the agency's own mailbox, as before round 132
        return own, None, ""
    use = got.get("settings") if isinstance(got.get("settings"), dict) else own
    brand = got.get("brand") if isinstance(got.get("brand"), dict) else None
    return dict(use), brand, str(got.get("why") or "")


def _box_lost(target: str, since: str) -> bool:
    """A platform mailbox's sign in ended while sending (round 132): record
    it against that mailbox (SENDER_LOST) and say so, so the agency's own
    record is left alone. False for the agency's own mailbox."""
    kind = str(_mail_parts(target).get("box") or "")
    if not kind:
        return False
    hook = SENDER_LOST
    if hook is not None:
        try:
            hook(kind, since)
        except Exception:  # noqa: BLE001 - best effort
            pass
    return True


def route_target(route: dict, settings: dict | None, secret, *, oid: str = "", slug: str = "",
                 name: str = "", include_lost: bool = False, org: dict | None = None) -> tuple[str, str] | None:
    """(channel, target) for one destination, with the thread of the client
    `slug` where the channel has threads; None when it cannot send (no
    webhook, a webhook that is not Slack's or Google Chat's, no mailbox, no
    token). `secret(name)` reads Secret Manager; a failed read raises."""
    kind = route.get("type")
    rid = str(route.get("id") or "")
    if kind in WEBHOOK_PREFIX:
        url = str(secret(route.get("secret") or "") or "")
        if not url.startswith(WEBHOOK_PREFIX[kind]):
            return None
        if kind == "google_chat" and slug:
            return (kind, json.dumps({"url": url, "thread_key": f"alerts-{slug}"[:120]}))
        return (kind, url)
    if kind == "email":
        to = [str(e) for e in (route.get("emails") or []) if EMAIL.match(str(e))][:MAX_EMAILS]
        thread = ({"key": thread_key(oid, rid, slug), "subject": thread_title(name, slug)} if slug else None)
        use, brand, _why = _sender_for(settings, oid, org)
        target = _mailbox_target(use, secret, to, include_lost=include_lost, thread=thread, brand=brand)
        return ("email", target) if target else None
    if kind == "asana":
        project = str(route.get("asana_project") or "").strip()
        if not project.isdigit():
            return None
        token = str(secret(route.get("secret") or "") or "").strip()
        if not token:
            return None
        mode = route.get("asana_mode") if route.get("asana_mode") in ASANA_MODES else "task_per_account"
        body = {"project": project, "token": token, "mode": mode}
        if slug and mode == "task_per_account":
            body["thread"] = {"key": thread_key(oid, rid, slug), "name": thread_title(name, slug)}
        return ("asana", json.dumps(body))
    return None


def org_target(settings: dict | None, secret, *, include_lost: bool = False) -> tuple[str, str] | None:
    """Round 120's view of an agency's settings: its first destination's
    (channel, target), None when it never set any up, ("none", "") when it
    chose none."""
    routes = routes_of(settings)
    if routes is None:
        return None
    if not routes:
        return ("none", "")
    return route_target(routes[0], settings, secret, include_lost=include_lost)


def _mailbox_is_lost(settings: dict | None) -> bool:
    return (dict(settings or {}).get("mailbox") or {}).get("status") == "needs_sign_in"


def _mailbox_lost(settings: dict | None) -> bool:
    """The agency sends email and its mailbox needs to sign in again."""
    return _mailbox_is_lost(settings) and any(r.get("type") == "email" for r in (routes_of(settings) or []))


def _read_org(oid: str) -> dict:
    from . import store
    snap = store.db().collection("orgs").document(oid).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def _read_secret(name: str) -> str:
    """Read as it is now, never from the ten minute cache: alerts are rare,
    and a webhook replaced or a mailbox signed in again is used at once."""
    from . import auth
    return auth.get_secret(name, fresh=True) if name else ""


def _oid(client: dict | None, org: dict | None) -> str:
    return str((client or {}).get("org_id") or (org or {}).get("id") or "").strip()


def _client_ident(client: dict | None) -> tuple[str, str]:
    """(slug, name) of the client an alert is about; ("", "") for one about
    the agency itself."""
    c = client or {}
    slug = str(c.get("client_slug") or c.get("slug") or "").strip()
    name = str(c.get("client_name") or c.get("name") or slug).strip()
    return slug, name


def _defaults() -> list[tuple[str, str]]:
    """September's own channels, from deploy.env."""
    out: list[tuple[str, str]] = []
    if config.SLACK_WEBHOOK:
        out.append(("slack", config.SLACK_WEBHOOK))
    if config.ALERT_WEBHOOK:
        out.append(("webhook", config.ALERT_WEBHOOK))
    return out


def _defaults_ids() -> list[tuple[str, str, str]]:
    """September's own channels with their destination ids."""
    return [(f"default:{ch}", ch, t) for ch, t in _defaults()]


def _cannot(route: dict) -> str:
    """Why a destination that covers the client cannot send, in words."""
    kind = (route or {}).get("type")
    if kind in WEBHOOK_PREFIX:
        return "No working webhook is saved for it."
    if kind == "email":
        return NO_MAILBOX
    if kind == "asana":
        return "Asana needs a project and a token."
    return "It cannot send."


def _client_mail(client: dict, org: dict | None, target: str, org_reader, secret_reader) -> str:
    """A client row's email channel (set by September's staff) is sent from
    its agency's signed in mailbox to the row's addresses, in the client's
    own thread. With no mailbox the bare addresses go through, and the send
    says why it cannot."""
    to = [a.strip() for a in target.split(",") if EMAIL.match(a.strip())][:MAX_EMAILS]
    oid = _oid(client, org)
    if not to:
        return target
    slug, name = _client_ident(client)
    thread = {"key": thread_key(oid, "row", slug), "subject": thread_title(name, slug)} if slug else None
    try:
        # Round 132: a client with no agency is sent from the platform's
        # mailbox (SENDER); without SENDER it has none, as before.
        held = (org if org is not None else (org_reader or _read_org)(oid)) if oid else None
        use, brand, _why = _sender_for((held or {}).get("alerts"), oid, held, no_agency=not oid)
        box = _mailbox_target(use, secret_reader or _read_secret, to, thread=thread, brand=brand)
    except Exception:  # noqa: BLE001 - said by the send, never raised
        box = None
    return box or target


# --- resolution -------------------------------------------------------------

def _resolve_ids(client, org, org_reader, secret_reader) -> tuple[list[tuple[str, str, str]], str, dict]:
    """resolve() with each target's destination id, a note for the foot of
    the message when it goes to September's channels only because the
    agency's mailbox needs to sign in again (so whoever reads it there knows
    why it came to them), and the agency's destinations that cover the
    client but cannot send right now, with why.

    Round 123: the ids are what the outbox (offer) records delivery against,
    so a destination that failed is tried again and one that took an alert
    never gets it twice. A client row's own channel is "row", an agency
    destination its route id, September's own channels "default:<channel>"."""
    blocked: dict[str, str] = {}
    if client:
        ch = str(client.get("alert_channel") or "").strip().lower()
        target = str(client.get("alert_target") or "").strip()
        if ch in CHANNELS and ch not in ("none", "in_platform"):
            if not target:
                return [], "", blocked
            if ch == "email":
                return [("row", "email", _client_mail(client, org, target, org_reader, secret_reader))], "", blocked
            return [("row", ch, target)], "", blocked
        if ch in ("none", "in_platform"):
            return [], "", blocked

    slug, name = _client_ident(client)
    oid = _oid(client, org)
    if org is not None or oid:
        try:
            held = org if org is not None else (org_reader or _read_org)(oid)
            settings = dict((held or {}).get("alerts") or {})
            routes = routes_of(settings)
        except Exception as exc:  # noqa: BLE001 - unreadable settings fall through
            settings, routes = {}, None
            # Not "removed": the outbox keeps the agency's destinations and
            # tries them again once the settings can be read.
            blocked["*"] = f"The agency's alert settings could not be read ({type(exc).__name__})."
        if routes is not None:
            if slug:
                chosen = [r for r in routes if covers(r, slug)]
            else:
                # About the agency itself: its all accounts destinations, or
                # every destination when it has none of those.
                chosen = [r for r in routes if clean_scope(r.get("scope"))["mode"] == "all"] or list(routes)
            if not chosen:
                return [], "", blocked
            read = secret_reader or _read_secret
            out, only_lost = [], True
            for r in chosen:
                rid, why = str(r.get("id") or ""), ""
                try:
                    got = route_target(r, settings, read, oid=oid, slug=slug, name=name, org=held)
                except Exception as exc:  # noqa: BLE001 - one destination's problem is its own
                    got, why = None, f"Its settings could not be read ({type(exc).__name__})."
                if got:
                    out.append((rid, got[0], got[1]))
                    continue
                lost = r.get("type") == "email" and _mailbox_is_lost(settings)
                if not why and not lost and r.get("type") == "email":
                    why = _sender_for(settings, oid, held)[2]
                blocked[rid] = why or (MAILBOX_LOST if lost else _cannot(r))
                if not lost:
                    only_lost = False
            if out:
                return out, "", blocked
            # Nothing the agency set up can send this one.
            fallback = _defaults_ids()
            return fallback, (REROUTED if fallback and only_lost else ""), blocked

    return _defaults_ids(), "", blocked


def _resolve(client, org, org_reader, secret_reader) -> tuple[list[tuple[str, str]], str]:
    """resolve(), plus the note for the foot of the message (_resolve_ids)."""
    got, note, _blocked = _resolve_ids(client, org, org_reader, secret_reader)
    return [(ch, target) for _d, ch, target in got], note


def resolve(client: dict | None = None, org: dict | None = None, *,
            org_reader=None, secret_reader=None) -> list[tuple[str, str]]:
    """Which (channel, target) pairs should receive this event.

    In order: the client row's own channel, then every destination its agency
    set up that covers the client (round 122), then September's defaults
    (deploy.env). An agency that chose "only inside the platform", or whose
    destinations cover other clients only, gets nothing sent outside it. An
    agency whose settings cannot be read, or none of whose destinations can
    send (its mailbox needs to sign in again, say), falls through to
    September's, because an alert that reaches the platform's own people beats
    one that reaches nobody.

    Unknown channel names are dropped rather than raising: a typo in a
    spreadsheet must not stop a pipeline.
    """
    return _resolve(client, org, org_reader, secret_reader)[0]


def _mark_mailbox(oid: str, reason: str, since: str = "") -> None:
    """Record on the agency's settings that its mailbox needs to sign in
    again: the Alerts page says so, and the next alert goes to September's
    channel instead of nowhere. Only when the mailbox on record is still the
    sign in that failed (`since`): someone may have signed in again, or
    disconnected, while this send was failing. Best effort, like everything
    here."""
    if not oid:
        return
    try:
        from . import store
        ref = store.db().collection("orgs").document(oid)
        snap = ref.get()
        held = (snap.to_dict() or {}) if snap.exists else {}
        box = dict((held.get("alerts") or {}).get("mailbox") or {})
        if not box.get("secret") or str(box.get("connected_at") or "") != str(since or ""):
            return
        ref.update({"alerts.mailbox.status": "needs_sign_in", "alerts.mailbox.status_at": _now(),
                    "alerts.mailbox.status_reason": str(reason or "")[:300]})
    except Exception:  # noqa: BLE001
        pass


# Audit SRC04-1: a shortcode stands alone, so 10:30:00 and a port keep their middle.
_SHORTCODE = re.compile(r"(?<![^\s(\[]):[a-z0-9_+-]+:(?![^\s.,!?)\]])\s*")


def plain(text: str) -> str:
    """Slack's :emoji: shortcodes read as noise everywhere else."""
    return _SHORTCODE.sub("", str(text or "")).strip()


def deliver(channel: str, target: str, text: str) -> str:
    """One send. "" when it went, else the reason in words. For a test button,
    which has to say what happened; send() below is the one that swallows."""
    fn = CHANNELS.get(channel)
    if not fn:
        return f"{channel!r} is not a channel this platform sends to."
    try:
        fn(target, text if channel == "slack" else plain(text))
        return ""
    except NotConfigured as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - reported, never raised
        return f"{type(e).__name__}: {str(e)[:200]}"


def send(text: str, client: dict | None = None, org: dict | None = None) -> list[str]:
    """Deliver to every resolved channel. Never raises.

    Returns the channel names that were attempted, so a caller can log what it
    tried. An empty list means in platform only, which is a valid state.
    """
    attempted: list[str] = []
    try:
        pairs, note = _resolve(client, org, None, None)
    except Exception:  # noqa: BLE001 - alerting must never break a run
        return attempted
    delivered, lost_since = False, None
    for channel, target in pairs:
        if channel not in CHANNELS:
            continue
        attempted.append(channel)
        why = deliver(channel, target, f"{text}\n{note}" if note else text)
        if not why:
            delivered = True
        elif channel == "email" and why == MAILBOX_LOST:
            since = str(_mail_parts(target).get("since") or "")
            if not _box_lost(target, since):
                lost_since = since
    if lost_since is not None:
        # Round 121: the mailbox's sign in is gone. Say so where the agency
        # looks; and when nothing else the agency set up took this alert
        # (round 122: a Slack destination may have), send it to September's
        # channel rather than lose it.
        _mark_mailbox(_oid(client, org), MAILBOX_LOST, lost_since)
        if not delivered:
            for other, where in _defaults():
                attempted.append(other)
                deliver(other, where, f"{text}\n{REROUTED}")
    return attempted


# --- once per destination, until it lands (round 123) ------------------------
# Codex's round 122 review, F01: the Brain claimed an incident before sending
# it and recorded what send() TRIED, so an alert every destination refused
# was on record as sent and never tried again, and with several destinations
# one that failed was never tried again once another had taken it. send()
# stays what it is for alerts that come back by themselves (a read that
# fails fails again next run). An event that happens once (an incident
# opening, a sign in failing, their recovery) goes through offer(): one
# record per event in `alert_outbox`, with each destination's own state.

OUTBOX = "alert_outbox"
OUTBOX_LEASES = "alert_outbox_leases"
# Each offer is a turn; a failed destination is tried again on the next turn
# (the Brain's pass every two hours, a pipeline run every hour) and given up
# after this many tries, with the last reason kept.
MAX_ATTEMPTS = 12
RETRY_AFTER = _dt.timedelta(minutes=10)
LEASE = _dt.timedelta(minutes=5)
SETTLED = ("sent", "gave_up", "dropped")
DROPPED = "The destination was removed, or no longer covers this account."
# Round 125 (Codex's round 124 review, F06): a destination is marked
# "sending" before its network call and settled right after it. One still
# "sending" when a later turn starts was cut off mid call (the process died),
# so nobody knows whether it arrived: it is tried again, which is at least
# once, never a silent loss, and at worst twice.
OUTCOME_UNKNOWN = ("Outcome unknown: the last attempt was cut off before it finished, so it is tried again "
                   "and may arrive twice.")
# An event closed for good before everyone had it (notify.retire): a newer
# message replaced it, or the schedule behind it was switched off.
FINAL = ("done", "retired")


def owed_spells(value) -> list[str]:
    """Round 592 (Codex C587-1, C591-1): the events whose "works again"
    answer is still owed, oldest first, from the stored value (a space
    separated string or a list). Never raises."""
    if isinstance(value, (list, tuple)):
        items = [str(x) for x in value]
    else:
        items = str(value or "").split()
    out = []
    for x in items:
        if x and x not in out:
            out.append(x)
    return out
# The agency's Alerts page lists its recent alerts from here.
ALERT_LOG = "alert_log"


def event_id(*parts) -> str:
    """A stable outbox id for an event: the same parts, the same id."""
    return hashlib.sha256("|".join(str(p or "") for p in parts).encode()).hexdigest()[:32]


def _outbox_db():
    from . import store
    return store.db()


def _iso(t) -> str:
    return t.isoformat(timespec="seconds")


def _when(value):
    try:
        t = _dt.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)


def _doc(ref) -> dict | None:
    snap = ref.get()
    return (snap.to_dict() or {}) if getattr(snap, "exists", False) else None


def _exists_error(exc) -> bool:
    return (type(exc).__name__ in ("Conflict", "AlreadyExists") or getattr(exc, "code", None) in (409, 6)
            or "already exists" in str(exc).lower())


def _precondition_error(exc) -> bool:
    return (type(exc).__name__ in ("FailedPrecondition", "Aborted") or getattr(exc, "code", None) in (412, 9, 10)
            or "precondition" in str(exc).lower())


class _Lost(Exception):
    """Another turn wrote the event's record after this turn last read or
    wrote it: this turn is no longer its owner, so it stops and writes
    nothing more."""


class _Record:
    """Compare and set writes to one outbox record (Codex's round 125 review,
    R125-05).

    Round 125 wrote the record with a plain set() and checked for a newer turn
    separately, which is not a fence: a turn that paused after taking its
    epoch and before its first write could, when it woke, write its stale
    copy over a newer turn's finished delivery, and the destination was sent
    again on the next offer. Now every write (the claim, each checkpoint and
    heartbeat, the completion, a retirement) succeeds only if the record is
    still exactly the one this turn last read or wrote: on the real store by
    its update time, a precondition the store enforces; on a store without
    update times by its revision, read again just before the write. A record
    that did not exist is created atomically. A write that loses raises
    _Lost. Network calls happen between writes, never inside one."""

    def __init__(self, db, ref):
        self.db, self.ref = db, ref
        snap = ref.get()
        exists = bool(getattr(snap, "exists", False))
        self.held = (snap.to_dict() or {}) if exists else None
        self.exists = exists
        self.stamp = getattr(snap, "update_time", None) if exists else None
        self.revision = int((self.held or {}).get("revision") or 0)

    def write(self, doc: dict) -> None:
        body = dict(doc, revision=self.revision + 1)
        try:
            if not self.exists:
                res = self.ref.create(body)
            elif self.stamp is not None and hasattr(self.db, "write_option"):
                res = self.ref.update(body, option=self.db.write_option(last_update_time=self.stamp))
            else:
                again = self.ref.get()
                cur = (again.to_dict() or {}) if getattr(again, "exists", False) else None
                if cur is None or int(cur.get("revision") or 0) != self.revision:
                    raise _Lost("the record changed")
                res = self.ref.set(body)
        except _Lost:
            raise
        except Exception as exc:  # noqa: BLE001
            if _exists_error(exc) or _precondition_error(exc):
                raise _Lost(str(exc)[:200]) from exc
            raise
        self.exists, self.revision = True, self.revision + 1
        self.stamp = getattr(res, "update_time", None)


def _turn(db, event: str, held: dict | None, now) -> dict | None:
    """This call's turn to deliver the event, or None while another call
    holds it. Each turn is an epoch whose lease document is CREATED
    atomically, so of two passes racing for one epoch exactly one gets it; a
    turn whose owner died is passed over once its lease has run out.

    Round 125 (F06): a turn writes its lease into the event before it sends
    anything and extends it after every destination (a heartbeat), so a live
    turn that has run longer than LEASE is still respected: only a lease that
    was released, or whose time ran out, is taken over.

    Round 126 (R125-05): taking an epoch is not yet owning the record. The
    turn owns it once its first compare and set write lands (_Record); a
    turn that took an epoch and then lost that write stops."""
    lease = (held or {}).get("lease") or {}
    until = _when(lease.get("until"))
    if lease.get("released") is False and until is not None and until > now:
        return None
    epoch = int(lease.get("epoch") or 0)
    for _ in range(16):
        epoch += 1
        ref = db.collection(OUTBOX_LEASES).document(f"{event}~e{epoch}")
        try:
            ref.create({"at": _iso(now)})
            return {"epoch": epoch, "until": _iso(now + LEASE)}
        except Exception as exc:  # noqa: BLE001
            if not _exists_error(exc):
                raise
        other = _when((_doc(ref) or {}).get("at"))
        if other is None or now - other < LEASE:
            return None
    return None


def _fenced(db, event: str, epoch: int) -> bool:
    """A newer turn has taken an epoch: this one stops before its next send.
    An early stop only; the record itself is fenced by _Record."""
    return _doc(db.collection(OUTBOX_LEASES).document(f"{event}~e{int(epoch) + 1}")) is not None


# Round 126 (R125-06): the destinations September's own channels add when the
# agency's mailbox has to sign in again are audience entries like any other
# ("fallback"), checkpointed the same way, so a process lost between two of
# them never sends the first one twice.
FALLBACK_NOT_NEEDED = "Not needed: one of the agency's own destinations took this alert."


def offer(event: str, text: str, client: dict | None = None, *, org: dict | None = None,
          kind: str = "", reply_to: str = "", db=None, now=None, targets=None, blocked=None,
          reroute: bool = True, sender=None, max_attempts: int | None = MAX_ATTEMPTS, lease_clock=None) -> dict:
    """Deliver an event once to each of its destinations, and keep trying
    the ones that failed. Never raises.

    The destinations are the ones the event resolves to (resolve()) the
    first time it is offered, its audience. A later offer of the same event
    sends only to those that have not taken it yet and still cover the
    account: a destination that took it never gets it twice, a destination
    the agency removed (or narrowed to other accounts) is dropped rather
    than surprised by an old alert, and one that fails is tried again on
    every offer until max_attempts. While nobody has taken the event yet,
    a destination added since joins the audience, so a broken setup that is
    fixed still hears about it.

    reply_to: the event this one answers (a recovery). Its audience is the
    destinations that took that event, so the recovery lands in the same
    thread (the email thread, the Google Chat thread, the Asana task).

    Round 124: targets [(destination id, channel, target)] and blocked
    {destination id: why} give the destinations explicitly instead of the
    agency's alert routes (a pacing subscription's own recipients, sent from
    the agency's alert mailbox); reroute=False keeps such an event away from
    September's own channels when the mailbox has to sign in again (it is a
    client's email, not an alert); sender replaces deliver for the event's
    own destinations (tests; the fallback channels always use deliver).

    Round 126: max_attempts=None (Codex's R125-01) is for an event whose
    owner closes it at a fixed time of its own (a pacing slot, retired when
    the next update comes due); every other event keeps MAX_ATTEMPTS. `now`
    is the time the attempt is scheduled under (RETRY_AFTER, tried_at);
    `lease_clock` gives the time the lease is measured by, which keeps moving
    while a long pass runs (R125-05). Without it the lease uses `now` when
    one is given (tests) and the real time otherwise.

    Returns {"state": "done" | "open" | "busy" | "retired" | "error", "new":
    destinations that took it on this call, "delivered", "waiting" (to be
    tried again), "audience"}. An empty audience (the agency chose inside
    the platform only, or no destination covers the account) is done, not
    failed. "retired": the event was closed for good (retire()); "busy":
    another turn holds it, or took this one over."""
    out = {"state": "open", "new": 0, "delivered": 0, "waiting": 0, "audience": 0}
    try:
        db = db if db is not None else _outbox_db()
        fixed = now is not None
        now = now or _dt.datetime.now(_dt.timezone.utc)
        if lease_clock is not None:
            clock = lease_clock
        elif fixed:
            def clock():
                return now
        else:
            def clock():
                return _dt.datetime.now(_dt.timezone.utc)
        ref = db.collection(OUTBOX).document(event)
        rec = _Record(db, ref)
        held = rec.held
        if held and held.get("state") in FINAL:
            return dict(out, state=held["state"], delivered=int(held.get("delivered") or 0),
                        audience=len(held.get("audience") or {}))
        turn = _turn(db, event, held, clock())
        if turn is None:
            return dict(out, state="busy")
        slug, _name = _client_ident(client)
        oid = _oid(client, org)
        doc = dict(held or {"event": event, "kind": kind, "client_slug": slug, "org_id": oid,
                            "created_at": _iso(now), "reply_to": reply_to, "audience": {}})
        doc["text"] = plain(text)[:1000]
        aud = {d: dict(s) for d, s in (doc.get("audience") or {}).items()}
        # Round 125 (F06): left "sending" by a turn that died mid call.
        for d, s in list(aud.items()):
            if s.get("state") == "sending":
                aud[d] = dict(s, state="failed", why=OUTCOME_UNKNOWN)
        explicit = targets is not None
        if not explicit:
            targets, note, blocked = _resolve_ids(client, org, None, None)
        else:
            targets, note, blocked = list(targets), "", dict(blocked or {})
        send_one = sender or deliver
        current = {d: (ch, target) for d, ch, target in targets}
        if reply_to:
            if not doc.get("seeded"):
                parent = _doc(db.collection(OUTBOX).document(reply_to)) or {}
                for d, s in (parent.get("audience") or {}).items():
                    if s.get("state") == "sent":
                        aud.setdefault(d, {"channel": s.get("channel") or "", "state": "pending", "attempts": 0})
                doc["seeded"] = True
        elif not any(s.get("state") == "sent" for s in aud.values()):
            for d, ch, _t in targets:
                aud.setdefault(d, {"channel": ch, "state": "pending", "attempts": 0})
            if explicit:
                # A named recipient who cannot be sent to yet (no mailbox
                # signed in) is part of the audience, tried again each turn
                # with the reason, so fixing the mailbox still delivers.
                for d in blocked:
                    if d != "*":
                        aud.setdefault(d, {"channel": "email", "state": "pending", "attempts": 0})
        lease = {"epoch": turn["epoch"], "until": turn["until"], "released": False}

        def save(final: bool = False) -> None:
            delivered = sum(1 for s in aud.values() if s.get("state") == "sent")
            waiting = sum(1 for s in aud.values() if s.get("state") in ("pending", "failed", "sending"))
            if final:
                lease.update(until=_iso(clock()), released=True)
            else:
                lease["until"] = _iso(clock() + LEASE)
            doc.update(audience=aud, delivered=delivered, waiting=waiting, updated_at=_iso(clock()),
                       state="open" if waiting or not final else "done", lease=dict(lease))
            rec.write(doc)

        def due(s) -> bool:
            if s.get("state") in SETTLED:
                return False
            tried = _when(s.get("tried_at"))
            return not (tried and now - tried < RETRY_AFTER)

        def settle(d, s, tries, why) -> None:
            if not why:
                aud[d] = dict(s, state="sent", attempts=tries, sent_at=_iso(now), tried_at=_iso(now), why="")
                out["new"] += 1
            else:
                cap = max_attempts is not None and tries >= max_attempts
                aud[d] = dict(s, state="gave_up" if cap else "failed", attempts=tries, tried_at=_iso(now),
                              why=str(why)[:300])
        lost = {}

        def attempt(d, channel, target, message, send_fn) -> None:
            # Checkpointed on its own: marked "sending" before the call and
            # settled right after it, each a compare and set write.
            s = aud[d]
            tries = int(s.get("attempts") or 0) + 1
            if _fenced(db, event, turn["epoch"]):
                raise _Lost("a newer turn took an epoch")
            aud[d] = dict(s, state="sending", attempts=tries, tried_at=_iso(now))
            save()
            why = send_fn(channel, target, message)
            if channel == "email" and why == MAILBOX_LOST:
                since = str(_mail_parts(target).get("since") or "")
                if not _box_lost(target, since):
                    lost["since"] = since
            settle(d, s, tries, why)
            if _fenced(db, event, turn["epoch"]):
                raise _Lost("a newer turn took an epoch")
            save()
        # Round 125 (F06): the audience and the lease are on record before
        # anything is sent. Round 126 (R125-05): this first write is the
        # claim, a compare and set against the record as it was read before
        # the turn was taken; a turn that lost it stops here.
        save()
        body = f"{text}\n{note}" if note else text
        for d in [x for x, s in aud.items() if not s.get("fallback")]:
            s = aud[d]
            if not due(s):
                continue
            unread = blocked.get("*") if not d.startswith("default:") else None
            if d not in current and d not in blocked and not unread:
                aud[d] = dict(s, state="dropped", why=DROPPED, tried_at=_iso(now))
                continue
            if d in current:
                attempt(d, current[d][0], current[d][1], body, send_one)
            else:
                settle(d, s, int(s.get("attempts") or 0) + 1, blocked.get(d) or unread)
        if "since" in lost:
            _mark_mailbox(oid, MAILBOX_LOST, lost["since"])
        # R125-06: September's channels when the agency's mailbox is lost and
        # nothing the agency set up has taken the alert, as durable entries.
        agency_sent = any(s.get("state") == "sent" for s in aud.values() if not s.get("fallback"))
        backups = [d for d, s in aud.items() if s.get("fallback")]
        if agency_sent:
            for d in backups:
                if aud[d].get("state") not in SETTLED:
                    aud[d] = dict(aud[d], state="dropped", why=FALLBACK_NOT_NEEDED, tried_at=_iso(now))
        elif reroute and ("since" in lost or any(aud[d].get("state") not in SETTLED for d in backups)):
            channels = {d: (ch, target) for d, ch, target in _defaults_ids()}
            if "since" in lost and not backups:
                for d, (ch, _target) in channels.items():
                    if d not in aud:
                        aud[d] = {"channel": ch, "state": "pending", "attempts": 0, "fallback": True}
                        backups.append(d)
                save()  # the fallback audience is on record before any of it is sent
            rerouted = f"{text}\n{REROUTED}"
            for d in backups:
                if not due(aud[d]):
                    continue
                if d not in channels:
                    aud[d] = dict(aud[d], state="dropped", why=DROPPED, tried_at=_iso(now))
                    continue
                attempt(d, channels[d][0], channels[d][1], rerouted, deliver)
        if _fenced(db, event, turn["epoch"]):
            return dict(out, state="busy")
        save(final=True)
        _log_for_agency(db, oid, event, doc)
        return dict(out, state=doc["state"], delivered=doc["delivered"], waiting=doc["waiting"], audience=len(aud))
    except _Lost:
        # Another turn owns the record now. What this turn already sent was
        # marked "sending" first, so the owner reads it as an outcome unknown.
        return dict(out, state="busy")
    except Exception:  # noqa: BLE001 - alerting must never break a run
        return dict(out, state="error")


def retire(event: str, why: str, *, db=None, now=None) -> bool:
    """Round 125 (F05): close an event for good before everyone has it,
    because a newer message replaced it or the schedule behind it was
    switched off. Destinations still waiting are marked not sent, with the
    reason, and nobody is sent it after this. True when the event is closed
    (or was already, or never existed); False while another turn holds it
    or the store cannot be written, so the caller tries again next time.
    Never raises. Round 126 (R125-05): the closing write is a compare and set
    like every other, so it never lands over a turn that wrote after it read."""
    try:
        db = db if db is not None else _outbox_db()
        now = now or _dt.datetime.now(_dt.timezone.utc)
        ref = db.collection(OUTBOX).document(event)
        rec = _Record(db, ref)
        held = rec.held
        if held is None or held.get("state") in FINAL:
            return True
        turn = _turn(db, event, held, now)
        if turn is None:
            return False
        aud = {d: dict(s) for d, s in (held.get("audience") or {}).items()}
        for d, s in aud.items():
            if s.get("state") not in SETTLED:
                aud[d] = dict(s, state="dropped", why=str(why)[:300], tried_at=_iso(now))
        doc = dict(held, audience=aud, state="retired", retired_why=str(why)[:300], waiting=0,
                   delivered=sum(1 for s in aud.values() if s.get("state") == "sent"), updated_at=_iso(now),
                   lease={"epoch": turn["epoch"], "until": _iso(now), "released": True})
        rec.write(doc)
        _log_for_agency(db, str(held.get("org_id") or ""), event, doc)
        return True
    except _Lost:
        return False
    except Exception:  # noqa: BLE001
        return False


def _log_for_agency(db, oid: str, event: str, doc: dict) -> None:
    """The agency's copy of an event's delivery, for its Alerts page: what
    it was about and where it did or did not land. Best effort."""
    if not oid:
        return
    try:
        db.collection("orgs").document(oid).collection(ALERT_LOG).document(event).set({
            "event": event, "kind": doc.get("kind") or "", "client_slug": doc.get("client_slug") or "",
            "text": str(doc.get("text") or "")[:300], "created_at": doc.get("created_at") or "",
            "updated_at": doc.get("updated_at") or "", "state": doc.get("state") or "",
            "audience": {d: {k: s.get(k) for k in ("channel", "state", "why", "attempts", "sent_at", "tried_at")}
                         for d, s in (doc.get("audience") or {}).items()}})
    except Exception:  # noqa: BLE001
        pass


def outbox_has(event: str, db=None) -> bool:
    """Was this event ever offered? Unknown (the store cannot be read) is
    treated as yes by callers that would otherwise announce it twice."""
    db = db if db is not None else _outbox_db()
    return _doc(db.collection(OUTBOX).document(event)) is not None
