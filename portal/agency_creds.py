"""September's own credentials, checked as September rather than as a client.

2026-09-09 (Jefe: "the token is just so I can use Google Ads, it should have
no bearing on the client using the tool"). He is right, and the way we found
out that our Google Ads developer token was wrong proves the point: through a
client's connect screen, which told him no Google Ads account was listed for
his login. That page blamed a client's sign in for an agency credential.

Three credentials are September's own. Not one of them belongs to a client, no
client can see or supply one, and each is used on every request for every
client:

  * the Google Ads developer token, sent on every Google Ads call we make
  * the Meta system user token, which reads every connected ad account
  * the warehouse service account, which reads the warehouse itself

Because they are shared, a failure is fleet wide rather than per client, and
the only honest place to say so is at the agency level, before any client
dashboard has to imply it. That is what this module computes.

Nothing here reads or returns a credential value. A probe answers with a state
and a sentence; the secret never leaves the function that used it. The verdict
is recorded with the moment it was taken, and an old verdict is shown with its
real age rather than being quietly refreshed, because a check whose time you
cannot see is a check you cannot trust.
"""
import time
from datetime import datetime, timezone

OK = "ok"
FAILING = "failing"
UNCONFIGURED = "unconfigured"
UNKNOWN = "unknown"

# The order is the order they are shown in, and it is the order of blast
# radius: Google Ads and Meta stop client reporting, the warehouse stops
# everything including this page.
CREDENTIALS = (
    ("gads", "Google Ads developer token",
     "Sent on every Google Ads read, for every client. No client has one."),
    ("meta", "Meta system user token",
     "Reads every connected Meta ad account. No client has one."),
    ("warehouse", "Warehouse service account",
     "Reads the warehouse every page is built from."),
    # Round 1004 (connectors review C10): the four the check used to skip.
    ("google_signin", "Google sign in client",
     "Every Google sign in (agency and client) and every Google token refresh uses it."),
    ("msads_app", "Microsoft Ads app",
     "Every Microsoft Ads sign in and refresh. Its secret ends on the date set in Azure."),
    ("msads_dev", "Microsoft Ads developer token",
     "Sent on every Microsoft Ads read. No client has one."),
    ("tiktok_app", "TikTok app",
     "Every TikTok sign in and read. No client has one."),
)

# Round 1004: a platform not set up at all is not an agency fault. An
# optional credential that is simply not stored says so on its own line and
# never moves the overall state or the banner; stored but broken still fails.
OPTIONAL = frozenset({"msads_app", "msads_dev", "tiktok_app"})

_RANK = {FAILING: 3, UNKNOWN: 2, UNCONFIGURED: 1, OK: 0}


def now_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def run(probes: dict, stamp: str | None = None) -> dict:
    """Run each probe once and return the recorded state.

    `probes` maps a credential key to a callable answering `(state, detail)`.
    A missing probe is UNKNOWN rather than OK: a check that did not run is not
    a check that passed.
    """
    results = []
    for key, label, why in CREDENTIALS:
        fn = probes.get(key)
        t0 = time.monotonic()
        if fn is None:
            state, detail = UNKNOWN, "No check ran."
        else:
            try:
                state, detail = fn()
            except Exception as exc:  # noqa: BLE001 - a failed probe is an answer
                state, detail = FAILING, f"{type(exc).__name__}: {str(exc)[:200]}"
        results.append({"key": key, "label": label, "why": why,
                        "state": state, "detail": str(detail)[:400],
                        "ms": round((time.monotonic() - t0) * 1000)})
    worst = max((_RANK.get(r["state"], 2) for r in results
                 if not (r["key"] in OPTIONAL and r["state"] == UNCONFIGURED)), default=2)
    state = next((s for s, n in _RANK.items() if n == worst), UNKNOWN)
    return {"checked_at": stamp or now_stamp(), "state": state, "results": results}


def age_words(checked_at: str, now: datetime | None = None) -> str:
    """How old the verdict is, in words, or that there is not one."""
    if not checked_at:
        return "never checked"
    try:
        then = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
    except ValueError:
        return "checked at an unreadable time"
    secs = (now or datetime.now(timezone.utc)) - then
    mins = int(secs.total_seconds() // 60)
    if mins < 1:
        return "checked just now"
    if mins < 60:
        return f"checked {mins} minute{'s' if mins != 1 else ''} ago"
    hours = mins // 60
    if hours < 48:
        return f"checked {hours} hour{'s' if hours != 1 else ''} ago"
    return f"checked {hours // 24} days ago"


def headline(doc: dict, now: datetime | None = None) -> str:
    """One sentence for the top of the agency index."""
    if not doc or not doc.get("results"):
        return ("September's own credentials have never been checked. Until they are, "
                "an empty client dashboard cannot be told apart from a broken agency "
                "credential.")
    bad = [r for r in doc["results"] if r["state"] == FAILING]
    # 2026-09-09, from the first live run: this said "was not checked, so
    # nothing is claimed" over a credential that HAD been checked, and whose
    # answer was that nothing is stored. Not checked and not configured are
    # different answers and the difference is the whole point of the page.
    none = [r for r in doc["results"] if r["state"] == UNCONFIGURED and r.get("key") not in OPTIONAL]
    unk = [r for r in doc["results"] if r["state"] == UNKNOWN]
    age = age_words(doc.get("checked_at", ""), now)
    if bad:
        names = ", ".join(r["label"] for r in bad)
        return (f"{names} is not working. This is September's credential, not a client's, "
                f"so it affects every client at once ({age}).")
    if none:
        names = ", ".join(r["label"] for r in none)
        return (f"{names} is not stored. Whether that matters depends on what resolves to "
                f"it, which each line below says ({age}).")
    if unk:
        names = ", ".join(r["label"] for r in unk)
        return f"{names} was not checked, so nothing is claimed about it ({age})."
    return f"September's own credentials are working ({age})."


def _dot(state: str) -> str:
    return {OK: "ok", FAILING: "neg", UNCONFIGURED: "warn"}.get(state, "warn")


def card(doc: dict, check_url: str, escape, now: datetime | None = None) -> str:
    """The agency's own credential state, as a card. `escape` is passed in so
    this module never imports the portal."""
    rows = ""
    for r in (doc or {}).get("results", []):
        rows += (f"<li><span class='{_dot(r['state'])}'>&#9679;</span> "
                 f"<b>{escape(r['label'])}</b>: {escape(r['detail'])}"
                 f"<br><span class='muted'>{escape(r['why'])}</span></li>")
    if not rows:
        rows = "<li>No check has been recorded.</li>"
    return (f"<div class='card'><h2>September's own credentials</h2>"
            f"<p class='muted'>{escape(headline(doc, now))}</p>"
            f"<ul class='ready credstate'>{rows}</ul>"
            f"<form method='post' action='{check_url}'>"
            f"<button class='btn' type='submit'>Check now</button></form>"
            f"<p class='foot'>These are September's, not a client's. A client never has "
            f"a developer token or a system user token, and never sees this page.</p>"
            f"</div>")


def banner(doc: dict, url: str, escape, now: datetime | None = None) -> str:
    """Shown on the index only when there is something to say. A working set of
    credentials earns no banner: the page is for clients, not for us."""
    if doc and doc.get("state") == OK:
        return ""
    tone = "warn" if not doc or doc.get("state") != FAILING else "neg"
    return (f"<div class='card {tone}'><b>September's own credentials</b>"
            f"<p class='muted'>{escape(headline(doc, now))}</p>"
            f"<a class='cred-go' href='{url}'>Open the credential check</a></div>")
