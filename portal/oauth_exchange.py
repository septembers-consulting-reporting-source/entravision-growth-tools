"""Round 999 (connectors review Nov 30, C4): the sign in token exchanges,
read without a raw 500.

The Google and Meta callbacks called `.json()` straight on the token
exchange. A network blip after the person granted access, or an answer
that was not JSON, raised and showed a bare server error; a Meta error on
the ad account list read as "this login cannot see any ad accounts"; and
the Google page said "We have been notified", which nothing did.

This module is pure apart from the one call it is handed: it runs it, and
says what happened in words a person can act on, with the platform's own
reason when the platform gave one. It never logs or returns a token.
"""

import re

NOT_ANSWERED = "{p} did not answer just now"
NOT_READABLE = "{p} answered with something that could not be read"
REASON_MAX = 200
_SPACE = re.compile(r"\s+")


def _clean(text) -> str:
    """One line, at most REASON_MAX characters, with anything shaped like a
    token taken out (a platform's message never needs one)."""
    s = _SPACE.sub(" ", str(text or "")).strip()
    s = re.sub(r"\b(?:EAA[A-Za-z0-9]{10,}|ya29\.[A-Za-z0-9._-]{10,}|1//[A-Za-z0-9._-]{10,}"
               r"|4/0[A-Za-z0-9_-]{10,}|AQ[A-Za-z0-9_-]{20,}|IGQ[A-Za-z0-9_-]{10,})", "[token]", s)
    # Any long unbroken run of token characters, whatever its shape.
    s = re.sub(r"[A-Za-z0-9._/+=-]{32,}", "[token]", s)
    return s[:REASON_MAX]


def call_json(fn, platform: str):
    """Run `fn()` (a requests call) and read its JSON body.

    Returns (body, reason): body is the decoded dict, or None with a reason
    when the call raised (not answered) or the answer was not a JSON object
    (not readable). An HTTP error status with a JSON body is returned as the
    body: the platform's error fields say why, and the caller reads them."""
    try:
        resp = fn()
    except Exception as exc:  # noqa: BLE001 - timeouts, broken connections, DNS: not answered
        import logging
        logging.getLogger(__name__).warning("%s sign in exchange failed: %s", platform, type(exc).__name__)
        return None, NOT_ANSWERED.format(p=platform)
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - an HTML error page, an empty body
        return None, NOT_READABLE.format(p=platform)
    if not isinstance(body, dict):
        return None, NOT_READABLE.format(p=platform)
    return body, ""


def google_reason(body) -> str:
    """Google's token endpoint error, in its own words: error, then its
    description when there is one."""
    b = body if isinstance(body, dict) else {}
    err = b.get("error")
    if isinstance(err, dict):   # some Google endpoints nest it
        err = err.get("status") or err.get("message")
    parts = [_clean(err), _clean(b.get("error_description"))]
    return (": ".join(p for p in parts if p) or "no reason given")[:REASON_MAX]


def meta_reason(body) -> str:
    """Meta's Graph error message, with its code when there is one."""
    b = body if isinstance(body, dict) else {}
    err = b.get("error")
    if isinstance(err, dict):
        msg = _clean(err.get("message"))
        code = err.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return (f"{msg} (code {code})" if msg else f"code {code}")[:REASON_MAX]
        return msg or "no reason given"
    return _clean(err) or "no reason given"


def meta_error(body) -> bool:
    """A Graph answer that is an error rather than data."""
    return isinstance(body, dict) and bool(body.get("error"))
